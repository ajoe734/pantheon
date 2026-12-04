#!/usr/bin/env python3
"""Download a fixed Actions artifact and verify its external ZIP seal.

Only non-secret release metadata is transported. Image archives stay on the VM.
The workflow supplies the upload action's ID and digest through job outputs or
resolves a named prior run attempt's artifact metadata from the Actions API;
neither an unverified filename nor a checksum inside the archive grants trust.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import select
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from .capture_dev_artifact_baseline import (
        ARTIFACT_ROOT,
        IMPLEMENTATIONS,
        INSTALLER,
        VM_HOME,
        CaptureError,
        digest,
        encoded,
        matches,
        read_implementation,
        seal_result,
        unique_object,
    )
    from .dev_artifact_compensation_evidence import (
        ENV_PREFIX,
        PREFIX as READBACK_PREFIX,
        mixed_summary,
        private_bytes,
        private_write,
        validate_readback,
    )
    from .dev_candidate_receipt import private_directory, validate_receipt
    from .dev_release_artifacts import (
        SERVICES as SEALED_SERVICES,
        SERVICE_NAME,
        STACK_FORMAT,
        _has_healthcheck,
        _stack_problems,
        failure_record,
        remote_failure_record,
    )
except ImportError:
    from capture_dev_artifact_baseline import (
        ARTIFACT_ROOT,
        IMPLEMENTATIONS,
        INSTALLER,
        VM_HOME,
        CaptureError,
        digest,
        encoded,
        matches,
        read_implementation,
        seal_result,
        unique_object,
    )
    from dev_artifact_compensation_evidence import (
        ENV_PREFIX,
        PREFIX as READBACK_PREFIX,
        mixed_summary,
        private_bytes,
        private_write,
        validate_readback,
    )
    from dev_candidate_receipt import private_directory, validate_receipt
    from dev_release_artifacts import (
        SERVICES as SEALED_SERVICES,
        SERVICE_NAME,
        STACK_FORMAT,
        _has_healthcheck,
        _stack_problems,
        failure_record,
        remote_failure_record,
    )


REPOSITORY = "ajoe734/pantheon"
MAX_ARCHIVE = 2 * 1024 * 1024
FILES = {"baseline": {"artifact-baseline.json", "SHA256SUMS"},
         "candidate": {"candidate-receipt.json"}}
ROUNDTRIP_STEADY_SCHEMA = "pantheon.dev-roundtrip-steady-readback.v1"


class RestoreExecutionError(CaptureError):
    """Whole-stack baseline restore failed on the remote VM."""

    def __init__(self, message: str, *, failure: dict | None = None,
                 mixed: str | None = None, exit_code: int = 75):
        super().__init__(message)
        self.failure = failure
        self.mixed = mixed
        self.exit_code = exit_code if type(exit_code) is int and 1 <= exit_code <= 255 else 75


def github(path: str) -> bytes:
    # gh owns authenticated API redirect handling. Never log its stderr (which
    # could include a signed download URL) or expose a token in command args.
    environment = dict(os.environ)
    if not environment.get("GITHUB_TOKEN"):
        raise CaptureError("authenticated Actions reader is unavailable")
    for name in ("GH_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        environment.pop(name, None)
    environment.update(GH_HOST="github.com", GH_PROMPT_DISABLED="1")
    with subprocess.Popen(["gh", "api", "--hostname", "github.com", "--method", "GET", path],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment) as process:
        data = bytearray()
        deadline = time.monotonic() + 60
        try:
            while True:
                if time.monotonic() >= deadline:
                    raise CaptureError("Actions evidence transport timed out")
                if not select.select([process.stdout], [], [], .1)[0]:
                    continue
                chunk = os.read(process.stdout.fileno(), min(65536, MAX_ARCHIVE + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_ARCHIVE:
                    raise CaptureError("Actions response exceeds the evidence size bound")
            if process.wait(timeout=max(.1, deadline - time.monotonic())):
                raise CaptureError("Actions evidence transport failed")
            return bytes(data)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


def unpack(raw: bytes, *, expected_digest: str, kind: str) -> dict[str, bytes]:
    matches(expected_digest, r"[0-9a-f]{64}")
    if kind not in FILES or len(raw) > MAX_ARCHIVE or hashlib.sha256(raw).hexdigest() != expected_digest:
        raise CaptureError("Actions archive differs from the external upload seal")
    result = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) != len(FILES[kind]) or {item.filename for item in entries} != FILES[kind]:
            raise CaptureError("Actions archive has unexpected or duplicate entries")
        for item in entries:
            mode = item.external_attr >> 16
            limit = 1024 * 1024 if item.filename == "artifact-baseline.json" else 65536
            if (item.is_dir() or stat.S_IFMT(mode) not in (0, stat.S_IFREG) or
                item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) or
                item.flag_bits & 1 or item.file_size <= 0 or item.file_size > limit):
                raise CaptureError("Actions archive entry is not bounded regular evidence")
            with archive.open(item) as stream:
                data = stream.read(limit + 1)
            if len(data) != item.file_size or len(data) > limit:
                raise CaptureError("Actions evidence entry size differs")
            result[item.filename] = data
    return result


def resolve_run_artifact(*, kind: str, run_id: str, attempt: str = "1", api=github) -> dict:
    for value in (run_id, attempt):
        matches(value, r"[1-9][0-9]{0,19}")
    if kind not in FILES:
        raise CaptureError("unknown evidence artifact kind")
    listing_raw = api(f"repos/{REPOSITORY}/actions/runs/{run_id}/artifacts")
    if len(listing_raw) > 65536:
        raise CaptureError("Actions run artifact listing exceeds its bound")
    listing = json.loads(listing_raw, object_pairs_hook=unique_object)
    if not isinstance(listing, dict) or not isinstance(listing.get("artifacts"), list):
        raise CaptureError("Actions run artifact listing is invalid")
    expected_name = f"pantheon-dev-artifact-{kind}-{run_id}-{attempt}"
    matched = [item for item in listing["artifacts"]
               if isinstance(item, dict) and item.get("name") == expected_name]
    if len(matched) != 1:
        raise CaptureError("Actions run does not have a unique matching attempt artifact")
    metadata = matched[0]
    workflow = metadata.get("workflow_run")
    raw_digest = metadata.get("digest")
    if (type(metadata.get("id")) is not int or metadata["id"] <= 0 or
        metadata.get("name") != expected_name or metadata.get("expired") is not False or
        not isinstance(raw_digest, str) or not raw_digest.startswith("sha256:") or
        type(metadata.get("size_in_bytes")) is not int or not 0 < metadata["size_in_bytes"] <= MAX_ARCHIVE or
        not isinstance(workflow, dict) or type(workflow.get("id")) is not int or workflow["id"] != int(run_id)):
        raise CaptureError("Actions artifact is not the exact prior-run attempt upload")
    matches(raw_digest.removeprefix("sha256:"), r"[0-9a-f]{64}")
    return metadata


def verify_baseline_files(files: dict[str, bytes], *, run_id: str, attempt: str) -> tuple[str, dict]:
    baseline_raw = files["artifact-baseline.json"]
    manifest_sha256 = hashlib.sha256(baseline_raw).hexdigest()
    sums_text = files["SHA256SUMS"].decode("utf-8")
    if sums_text != f"{manifest_sha256}  artifact-baseline.json\n":
        raise CaptureError("baseline SHA256SUMS does not match artifact-baseline.json")
    manifest = json.loads(baseline_raw, object_pairs_hook=unique_object)
    if not isinstance(manifest, dict) or not isinstance(manifest.get("identity"), dict):
        raise CaptureError("baseline manifest identity is invalid")
    identity = manifest["identity"]
    if identity.get("run_id") != run_id or identity.get("attempt") != attempt:
        raise CaptureError("baseline manifest identity does not match requested run and attempt")
    folder = ARTIFACT_ROOT / f"baseline-{identity['run_id']}-{identity['attempt']}-{identity.get('candidate_id', '')}"
    sealed, _ = seal_result(encoded({
        "manifest_path": str(folder / "manifest.json"),
        "manifest_sha256": manifest_sha256,
        "manifest": manifest,
    }), identity)
    if sealed != baseline_raw:
        raise CaptureError("baseline bytes differ from sealed bytes")
    return manifest_sha256, manifest


def verify_candidate_files(files: dict[str, bytes], *, run_id: str, attempt: str,
                           baseline_manifest: dict | None = None,
                           baseline_manifest_sha256: str | None = None) -> tuple[str, dict]:
    receipt_raw = files["candidate-receipt.json"]
    receipt = json.loads(receipt_raw, object_pairs_hook=unique_object)
    if not isinstance(receipt, dict):
        raise CaptureError("candidate receipt is invalid")
    inner = receipt.get("candidate_image_manifest")
    identity = inner.get("identity") if isinstance(inner, dict) else receipt.get("identity")
    if not isinstance(identity, dict):
        raise CaptureError("candidate receipt identity is invalid")
    if identity.get("run_id") != run_id or identity.get("attempt") != attempt:
        raise CaptureError("candidate receipt identity does not match requested run and attempt")
    if encoded(receipt) != receipt_raw:
        raise CaptureError("candidate receipt is not canonical JSON")
    candidate_sha256 = matches(str(receipt.get("candidate_image_manifest_sha256") or ""), r"[0-9a-f]{64}")
    if baseline_manifest is not None and baseline_manifest_sha256 is not None:
        context = {
            "schema_version": "pantheon.dev-candidate-receipt-context.v1",
            "identity": baseline_manifest["identity"],
            "baseline_manifest_sha256": baseline_manifest_sha256,
            "guard_lease_id": baseline_manifest["capture_lease_id"],
        }
        if validate_receipt(receipt, context) != candidate_sha256:
            raise CaptureError("candidate receipt differs from its externally trusted seal")
    return candidate_sha256, receipt


def _write_files(output_dir: Path, files: dict[str, bytes]) -> None:
    if not output_dir.is_absolute() or output_dir.resolve() != output_dir:
        raise CaptureError("artifact destination is not canonical")
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_directory(output_dir)
    for name, data in files.items():
        fd = os.open(output_dir / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
    fd = os.open(output_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fetch(*, kind: str, artifact_id: str | None = None, expected_digest: str | None = None,
          run_id: str, attempt: str = "1", output_dir: Path, api=github) -> dict[str, str]:
    if (artifact_id is None) != (expected_digest is None):
        raise CaptureError("Actions artifact ID and digest must be provided together")
    for value in (run_id, attempt):
        matches(value, r"[1-9][0-9]{0,19}")
    if kind not in FILES:
        raise CaptureError("unknown evidence artifact kind")
    discovered = artifact_id is None and expected_digest is None
    if discovered:
        metadata = resolve_run_artifact(kind=kind, run_id=run_id, attempt=attempt, api=api)
        artifact_id = str(metadata["id"])
        expected_digest = metadata["digest"].removeprefix("sha256:")
        endpoint = f"repos/{REPOSITORY}/actions/artifacts/{artifact_id}"
    else:
        assert artifact_id is not None and expected_digest is not None
        matches(artifact_id, r"[1-9][0-9]{0,19}")
        matches(expected_digest, r"[0-9a-f]{64}")
        endpoint = f"repos/{REPOSITORY}/actions/artifacts/{artifact_id}"
        metadata_raw = api(endpoint)
        if len(metadata_raw) > 65536:
            raise CaptureError("Actions metadata exceeds its bound")
        metadata = json.loads(metadata_raw, object_pairs_hook=unique_object)
        if not isinstance(metadata, dict):
            raise CaptureError("Actions artifact metadata is invalid")
        workflow = metadata.get("workflow_run")
        expected_name = f"pantheon-dev-artifact-{kind}-{run_id}-{attempt}"
        if (type(metadata.get("id")) is not int or metadata["id"] != int(artifact_id) or
            metadata.get("name") != expected_name or metadata.get("expired") is not False or
            metadata.get("digest") != "sha256:" + expected_digest or
            type(metadata.get("size_in_bytes")) is not int or not 0 < metadata["size_in_bytes"] <= MAX_ARCHIVE or
            not isinstance(workflow, dict) or type(workflow.get("id")) is not int or workflow["id"] != int(run_id)):
            raise CaptureError("Actions artifact is not the exact same-run upload")
    raw = api(endpoint + "/zip")
    if len(raw) != metadata["size_in_bytes"]:
        raise CaptureError("Actions archive length differs from authenticated metadata")
    files = unpack(raw, expected_digest=expected_digest, kind=kind)
    extra: dict[str, str] = {}
    if discovered:
        if kind == "baseline":
            manifest_sha256, manifest = verify_baseline_files(files, run_id=run_id, attempt=attempt)
            extra = {
                "manifest_path": str(output_dir / "artifact-baseline.json"),
                "manifest_sha256": manifest_sha256,
                "previous_backend_sha": manifest["identity"]["previous_backend_sha"],
                "previous_frontend_sha": manifest["identity"]["previous_frontend_sha"],
            }
        else:
            candidate_sha256, _ = verify_candidate_files(files, run_id=run_id, attempt=attempt)
            extra = {
                "receipt_file": str(output_dir / "candidate-receipt.json"),
                "candidate_image_manifest_sha256": candidate_sha256,
            }
    _write_files(output_dir, files)
    return {"artifact_id": artifact_id, "artifact_sha256": expected_digest,
            "run_id": run_id, "attempt": attempt, "kind": kind, "output_dir": str(output_dir), **extra}


def _read_regular_file(path: Path, limit: int = 1024 * 1024) -> bytes:
    if not path.is_absolute() or path.resolve() != path or path.is_symlink() or not path.is_file():
        raise CaptureError("input file must be a canonical regular file")
    raw = path.read_bytes()
    if not raw or len(raw) > limit:
        raise CaptureError("input file size exceeds bound")
    return raw


def parse_accepted_deployment_pair(deployment_manifest: dict, *, expected_bff_url: str | None = None) -> tuple[str, str]:
    if not isinstance(deployment_manifest, dict):
        raise CaptureError("hosted deployment.json must be a JSON object")
    if (deployment_manifest.get("schemaVersion") != 1 or
        deployment_manifest.get("app") != "execute-plans" or
        deployment_manifest.get("repository") != "ajoe734/execute-plans" or
        deployment_manifest.get("sourceBranch") != "dev" or
        deployment_manifest.get("bffCommitEvidence") is not True or
        deployment_manifest.get("deploymentState") != "accepted"):
        raise CaptureError("hosted deployment.json is not an accepted Pantheon dev release")
    if expected_bff_url is not None:
        bff_section = deployment_manifest.get("bff")
        if not isinstance(bff_section, dict) or str(bff_section.get("baseUrl") or "").rstrip("/") != expected_bff_url.rstrip("/"):
            raise CaptureError("hosted deployment.json is not bound to the expected BFF endpoint")
    backend_claims = [deployment_manifest[key] for key in ("bffCommit", "bffSourceCommitSha") if key in deployment_manifest]
    if "bff" in deployment_manifest:
        if not isinstance(deployment_manifest["bff"], dict) or "sourceCommitSha" not in deployment_manifest["bff"]:
            raise CaptureError("hosted deployment.json has invalid nested bff release identity")
        backend_claims.append(deployment_manifest["bff"]["sourceCommitSha"])
    frontend_claims = [deployment_manifest[key] for key in ("frontendSha", "commit") if key in deployment_manifest]
    if "frontend" in deployment_manifest:
        if not isinstance(deployment_manifest["frontend"], dict) or "commitSha" not in deployment_manifest["frontend"]:
            raise CaptureError("hosted deployment.json has invalid nested frontend release identity")
        frontend_claims.append(deployment_manifest["frontend"]["commitSha"])
    if not backend_claims or len(set(backend_claims)) != 1 or not isinstance(backend_claims[0], str):
        raise CaptureError("hosted deployment.json lacks a unique backend release identity")
    if not frontend_claims or len(set(frontend_claims)) != 1 or not isinstance(frontend_claims[0], str):
        raise CaptureError("hosted deployment.json lacks a unique frontend release identity")
    backend_sha = matches(backend_claims[0], r"[0-9a-f]{40}")
    frontend_sha = matches(frontend_claims[0], r"[0-9a-f]{40}")
    return backend_sha, frontend_sha


def _git_is_ancestor(repo_root: Path, commit_sha: str, ref: str = "refs/remotes/origin/dev") -> bool:
    matches(commit_sha, r"[0-9a-f]{40}")
    if not repo_root.is_absolute() or repo_root.resolve() != repo_root or not repo_root.is_dir():
        raise CaptureError("controller checkout is not canonical")
    check_ref = ref
    probe = subprocess.run(["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", check_ref],
                           capture_output=True, text=True, timeout=15)
    if probe.returncode != 0:
        check_ref = "HEAD"
    result = subprocess.run(["git", "-C", str(repo_root), "merge-base", "--is-ancestor", commit_sha, check_ref],
                            capture_output=True, text=True, timeout=15)
    return result.returncode == 0


def steady_service_drift(baseline_manifest: dict, container_states) -> dict[str, str]:
    """Steady baseline services that are stopped, missing or on a non-baseline image.

    ``container_states`` is a list of ``{"service", "state", "image_id"}`` rows
    recorded from the live non-one-off Compose containers. Baseline services are
    the ``running`` rows of the v2 ``stack_baseline`` (or, for a v1 baseline, the
    sealed three-image bundle). Returns ``{service: reason}``; empty means none.
    """
    if not isinstance(container_states, list):
        raise CaptureError("steady service state must be a JSON list of container rows")
    stack = baseline_manifest.get("stack_baseline")
    if isinstance(stack, dict) and isinstance(stack.get("services"), dict):
        expected = {name: row["image_id"] for name, row in stack["services"].items()
                    if isinstance(row, dict) and row.get("state") == "running" and isinstance(row.get("image_id"), str)}
    else:
        bundle = baseline_manifest.get("image_bundle")
        services = bundle.get("services") if isinstance(bundle, dict) else None
        if not isinstance(services, dict):
            raise CaptureError("baseline manifest lacks a steady service image record")
        expected = {name: row["image_id"] for name, row in services.items()
                    if isinstance(row, dict) and isinstance(row.get("image_id"), str)}
    live: dict[str, list[dict]] = {}
    for row in container_states:
        if (not isinstance(row, dict) or not isinstance(row.get("service"), str) or
                not isinstance(row.get("state"), str) or not isinstance(row.get("image_id"), str)):
            raise CaptureError("steady service state row is invalid")
        live.setdefault(row["service"], []).append(row)
    drift: dict[str, str] = {}
    for service, image_id in sorted(expected.items()):
        rows = live.get(service, [])
        if len(rows) != 1:
            drift[service] = "container-missing" if not rows else "container-ambiguous"
        elif rows[0]["image_id"] != image_id:
            drift[service] = "stopped-on-non-baseline-image" if rows[0]["state"] != "running" else "non-baseline-image"
        elif rows[0]["state"] != "running":
            drift[service] = "stopped"
    return drift


def steady_service_restart_loop(first, second) -> dict[str, str]:
    """Steady services that are restart-looping between two samples.

    Both arguments are ``{"service", "state", "restart_count", "oom_killed"}``
    row lists from read-only ``docker inspect``. A service loops when its restart
    count grew between the samples, either sample reports OOMKilled, or either
    sample's state is ``restarting``. A start-up restart that ended before the
    first sample (same count in both) is not a loop. Container health status and
    readiness contents are deliberately not inputs. Returns ``{service: reason}``.
    """
    def index(rows_, label):
        if not isinstance(rows_, list):
            raise CaptureError(f"{label} steady sample must be a JSON list of container rows")
        by_service: dict[str, dict] = {}
        for row in rows_:
            if (not isinstance(row, dict) or not isinstance(row.get("service"), str) or
                    not isinstance(row.get("state"), str)):
                raise CaptureError(f"{label} steady sample row is invalid")
            if (not isinstance(row.get("restart_count"), int) or isinstance(row.get("restart_count"), bool) or
                    not isinstance(row.get("oom_killed"), bool)):
                raise CaptureError(f"{label} steady sample row for {row['service']} lacks restart_count/oom_killed")
            by_service[row["service"]] = row
        return by_service

    a, b = index(first, "first"), index(second, "second")
    loops: dict[str, str] = {}
    for service in sorted(set(a) | set(b)):
        ra, rb = a.get(service), b.get(service)
        present = [r for r in (ra, rb) if r is not None]
        if not any(r["state"] in ("running", "restarting") for r in present):
            continue  # not a steady running service (exited one-shot, etc.)
        if any(r["state"] == "restarting" for r in present):
            loops[service] = "restarting"
        elif any(r["oom_killed"] for r in present):
            loops[service] = "oom-killed"
        elif ra is not None and rb is not None and rb["restart_count"] > ra["restart_count"]:
            loops[service] = f"restart-count-grew-{ra['restart_count']}-to-{rb['restart_count']}"
    return loops


def parse_stack_rows(raw: bytes) -> dict[str, list[dict]]:
    """Parse Compose container rows emitted by ``STACK_FORMAT`` (NDJSON or JSON list).

    One-off containers (``oneoff == "True"``) are dropped. Each remaining row is
    normalized to the exact structure consumed by ``dev_release_artifacts._stack_problems``.
    """
    if not isinstance(raw, bytes) or not raw.strip() or len(raw) > 1024 * 1024:
        raise CaptureError("roundtrip steady rows must be bounded non-empty JSON")
    stripped = raw.lstrip()
    if stripped.startswith(b"["):
        parsed = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(parsed, list):
            raise CaptureError("roundtrip steady rows JSON must be a list")
        items = parsed
    else:
        items = []
        for line in raw.splitlines():
            if not line.strip():
                continue
            items.append(json.loads(line, object_pairs_hook=unique_object))
    if not items:
        raise CaptureError("roundtrip steady rows list is empty")
    rows: dict[str, list[dict]] = {}
    for item in items:
        if not isinstance(item, dict):
            raise CaptureError("roundtrip steady row must be a JSON object")
        if item.get("oneoff") == "True":
            continue
        service = item.get("service")
        if not isinstance(service, str) or not SERVICE_NAME.fullmatch(service):
            raise CaptureError("roundtrip steady row has invalid service name")
        image_id = item.get("image_id")
        if not isinstance(image_id, str):
            raise CaptureError("roundtrip steady row lacks image_id")
        matches(image_id, r"sha256:[0-9a-f]{64}")
        status = item.get("status") if "status" in item else item.get("state")
        if not isinstance(status, str) or not status:
            raise CaptureError(f"roundtrip steady row for {service} lacks status")
        exit_code = item.get("exit_code", 0)
        if type(exit_code) is not int:
            raise CaptureError(f"roundtrip steady row for {service} has invalid exit_code")
        if "health_test" in item:
            health_test = item["health_test"]
        elif "has_healthcheck" in item:
            if type(item["has_healthcheck"]) is not bool:
                raise CaptureError(f"roundtrip steady row for {service} has invalid has_healthcheck")
            health_test = ["CMD", "true"] if item["has_healthcheck"] else None
        else:
            health_test = None
        health = item.get("health")
        if health is not None and not isinstance(health, str):
            raise CaptureError(f"roundtrip steady row for {service} has invalid health")
        rows.setdefault(service, []).append({
            "service": service,
            "oneoff": "False",
            "image_id": image_id,
            "status": status,
            "exit_code": exit_code,
            "health_test": health_test,
            "health": health,
        })
    return rows


def verify_roundtrip_steady_state(
    *,
    leg: str,
    baseline_manifest: dict,
    candidate_receipt: dict,
    observed_rows: dict[str, list[dict]],
    candidate_expectation: dict | None = None,
) -> dict:
    """Verify every expected steady service for a component-only roundtrip leg.

    Reuses ``dev_release_artifacts._stack_problems``. The three sealed services
    must match the exact leg (baseline for ``baseline``, candidate for
    ``candidate``/``final``); every other expected steady service must match the
    already-verified candidate expectation.
    """
    if leg not in ("candidate", "baseline", "final"):
        raise CaptureError("roundtrip leg must be candidate, baseline, or final")
    if not isinstance(observed_rows, dict):
        raise CaptureError("observed steady rows must be indexed by service")
    bundle_services = (baseline_manifest.get("image_bundle") or {}).get("services")
    if not isinstance(bundle_services, dict) or not set(SEALED_SERVICES).issubset(bundle_services):
        raise CaptureError("baseline manifest lacks sealed image bundle services")
    baseline_sealed = {
        s: matches(str((bundle_services[s] or {}).get("image_id") or ""), r"sha256:[0-9a-f]{64}")
        for s in SEALED_SERVICES
    }
    inner_candidate = candidate_receipt.get("candidate_image_manifest")
    cand_services = (inner_candidate if isinstance(inner_candidate, dict) else candidate_receipt).get("services")
    if not isinstance(cand_services, dict) or not set(SEALED_SERVICES).issubset(cand_services):
        raise CaptureError("candidate receipt lacks sealed candidate services")
    candidate_sealed = {
        s: matches(str((cand_services[s] or {}).get("image_id") or ""), r"sha256:[0-9a-f]{64}")
        for s in SEALED_SERVICES
    }
    stack = baseline_manifest.get("stack_baseline")
    if isinstance(stack, dict) and isinstance(stack.get("services"), dict):
        baseline_running = {
            name: row for name, row in stack["services"].items()
            if isinstance(row, dict) and row.get("state") == "running" and isinstance(row.get("image_id"), str)
        }
    else:
        baseline_running = {
            s: {"image_id": baseline_sealed[s], "state": "running", "has_healthcheck": True, "healthy_at_capture": True}
            for s in SEALED_SERVICES
        }

    expected_services: dict[str, dict] = {}
    if leg == "candidate":
        expected_names = (
            set(baseline_running)
            | {s for s, rows in observed_rows.items() if any(c["status"] in ("running", "restarting", "paused") for c in rows)}
            | set(SEALED_SERVICES)
        )
        for service in sorted(expected_names):
            if service in SEALED_SERVICES:
                expected_services[service] = {
                    "image_id": candidate_sealed[service],
                    "state": "running",
                    "has_healthcheck": True,
                    "healthy_at_capture": True,
                }
                continue
            containers = observed_rows.get(service, [])
            base_row = baseline_running.get(service)
            if len(containers) == 1:
                has_hc = _has_healthcheck(containers[0])
                expected_services[service] = {
                    "image_id": containers[0]["image_id"],
                    "state": "running",
                    "has_healthcheck": has_hc,
                    "healthy_at_capture": has_hc,
                }
            else:
                has_hc = bool(base_row.get("has_healthcheck")) if base_row else False
                image_id = base_row["image_id"] if base_row else containers[0]["image_id"]
                expected_services[service] = {
                    "image_id": image_id,
                    "state": "running",
                    "has_healthcheck": has_hc,
                    "healthy_at_capture": has_hc,
                }
    else:
        if (not isinstance(candidate_expectation, dict) or
                candidate_expectation.get("schema_version") != ROUNDTRIP_STEADY_SCHEMA or
                candidate_expectation.get("leg") != "candidate" or
                candidate_expectation.get("passed") is not True or
                not isinstance(candidate_expectation.get("services"), dict)):
            raise CaptureError("roundtrip leg requires a passing candidate steady-state expectation")
        cand_map = candidate_expectation["services"]
        if not (set(baseline_running) | set(SEALED_SERVICES)).issubset(cand_map):
            raise CaptureError("candidate steady-state expectation omits baseline steady services")
        for service, row in sorted(cand_map.items()):
            if not isinstance(service, str) or not SERVICE_NAME.fullmatch(service) or not isinstance(row, dict):
                raise CaptureError("candidate steady-state expectation service row is invalid")
            if service in SEALED_SERVICES:
                continue
            image_id = matches(str(row.get("expected_image_id") or ""), r"sha256:[0-9a-f]{64}")
            has_hc = row.get("has_healthcheck")
            if type(has_hc) is not bool:
                raise CaptureError(f"candidate steady-state expectation for {service} lacks boolean has_healthcheck")
            expected_services[service] = {
                "image_id": image_id,
                "state": "running",
                "has_healthcheck": has_hc,
                "healthy_at_capture": has_hc,
            }
        leg_sealed = baseline_sealed if leg == "baseline" else candidate_sealed
        for service in SEALED_SERVICES:
            expected_services[service] = {
                "image_id": leg_sealed[service],
                "state": "running",
                "has_healthcheck": True,
                "healthy_at_capture": True,
            }

    hard, soft = _stack_problems({"services": expected_services}, observed_rows)
    faults = dict(sorted({**soft, **hard}.items()))
    services_report = {}
    for service, exp in sorted(expected_services.items()):
        containers = observed_rows.get(service, [])
        single = containers[0] if len(containers) == 1 else None
        services_report[service] = {
            "expected_image_id": exp["image_id"],
            "observed_image_id": single["image_id"] if single is not None else None,
            "state": single["status"] if single is not None else None,
            "has_healthcheck": exp["has_healthcheck"],
            "health": single["health"] if single is not None else None,
        }
    return {
        "schema_version": ROUNDTRIP_STEADY_SCHEMA,
        "leg": leg,
        "passed": not faults,
        "faults": faults,
        "expected_service_count": len(expected_services),
        "verified_service_count": sum(1 for svc in expected_services if svc not in faults),
        "services": services_report,
    }


def verify_restore_accepted_baseline_preconditions(
    *,
    baseline_manifest: dict,
    deployment_manifest: dict,
    bff_version: dict,
    repo_root: Path | None = None,
    expected_bff_url: str | None = None,
    is_ancestor=None,
    steady_services: list | None = None,
) -> dict:
    if not isinstance(baseline_manifest, dict) or not isinstance(baseline_manifest.get("identity"), dict):
        raise CaptureError("baseline manifest lacks identity")
    identity = baseline_manifest["identity"]
    previous_backend_sha = matches(str(identity.get("previous_backend_sha") or ""), r"[0-9a-f]{40}")
    previous_frontend_sha = matches(str(identity.get("previous_frontend_sha") or ""), r"[0-9a-f]{40}")
    frontend = baseline_manifest.get("frontend")
    if (not isinstance(frontend, dict) or
        frontend.get("backend_sha") != previous_backend_sha or
        frontend.get("frontend_sha") != previous_frontend_sha):
        raise CaptureError("baseline manifest frontend pair does not match previous identity")
    accepted_backend_sha, accepted_frontend_sha = parse_accepted_deployment_pair(
        deployment_manifest, expected_bff_url=expected_bff_url
    )
    if (previous_backend_sha, previous_frontend_sha) != (accepted_backend_sha, accepted_frontend_sha):
        raise CaptureError("baseline previous pair differs from hosted deployment.json accepted pair")
    if not isinstance(bff_version, dict):
        raise CaptureError("live /bff/version response must be a JSON object")
    live_backend_sha = bff_version.get("source_commit_sha")
    if not isinstance(live_backend_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", live_backend_sha):
        raise CaptureError("live /bff/version lacks an exact 40-hex source_commit_sha")
    steady_drift = steady_service_drift(baseline_manifest, steady_services) if steady_services is not None else {}
    if live_backend_sha == accepted_backend_sha and not steady_drift:
        raise CaptureError("live /bff/version already matches the accepted backend; no drift to restore")
    checker = is_ancestor
    if checker is None:
        if repo_root is None:
            raise CaptureError("repo_root or is_ancestor is required to verify Pantheon dev containment")
        checker = lambda sha: _git_is_ancestor(repo_root, sha)
    if not checker(live_backend_sha):
        raise CaptureError("live /bff/version source_commit_sha is not contained in Pantheon dev")
    if not checker(accepted_backend_sha):
        raise CaptureError("accepted backend SHA is not contained in Pantheon dev")
    return {
        "accepted_backend_sha": accepted_backend_sha,
        "accepted_frontend_sha": accepted_frontend_sha,
        "drifted_backend_sha": live_backend_sha,
        "steady_service_drift": steady_drift,
        "candidate_backend_sha": matches(str(identity.get("candidate_backend_sha") or ""), r"[0-9a-f]{40}"),
        "candidate_frontend_sha": matches(str(identity.get("candidate_frontend_sha") or ""), r"[0-9a-f]{40}"),
        "candidate_id": matches(str(identity.get("candidate_id") or ""), r"[0-9a-f]{64}"),
        "controller_sha": matches(str(identity.get("controller_sha") or ""), r"[0-9a-f]{40}"),
        "run_id": matches(str(identity.get("run_id") or ""), r"[1-9][0-9]{0,19}"),
        "attempt": matches(str(identity.get("attempt") or ""), r"[1-9][0-9]{0,19}"),
    }


def _extract_shell_function(script_text: str, name: str) -> str:
    marker = f"{name}() {{"
    start = script_text.index(marker)
    following = re.search(r"\n[A-Za-z_][A-Za-z_0-9]*\(\) \{", script_text[start:])
    if following is None:
        raise CaptureError(f"shell function {name} boundary not found")
    chunk = script_text[start:start + following.start()]
    return chunk[:chunk.rindex("\n}\n") + 3]


def build_restore_remote_script(
    *,
    repo_root: Path,
    current_controller_sha: str,
    implementations: dict[str, bytes],
    identity: dict[str, str],
    manifest_path: str,
    manifest_sha256: str,
    candidate_image_manifest_path: str,
    candidate_image_manifest_sha256: str,
    compose_file: str,
    env: dict[str, str],
    artifact_root: Path | None = None,
    vm_source_repo: Path | None = None,
) -> bytes:
    effective_artifact_root = ARTIFACT_ROOT if artifact_root is None else artifact_root
    effective_source_repo = (VM_HOME / "pantheon") if vm_source_repo is None else vm_source_repo
    deploy_script_path = repo_root / "scripts" / "deploy_nonprod_vm.sh"
    deploy_text = _read_regular_file(deploy_script_path, 512 * 1024).decode("utf-8")
    memory_fn = _extract_shell_function(deploy_text, "memory_llm_bridge_env")
    runtime_fn = _extract_shell_function(deploy_text, "with_dev_bff_runtime_env")
    run_driver_fn = _extract_shell_function(deploy_text, "run_dev_artifact_driver")
    # Authenticate the current controller directory while still passing the
    # baseline's original identity controller_sha to the driver CLI.
    run_driver_fn = run_driver_fn.replace(
        '"${PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA}" <<\'ARTIFACT_PY\'',
        '"${PANTHEON_DEV_ARTIFACT_DRIVER_CONTROLLER_SHA}" <<\'ARTIFACT_PY\'',
        1,
    )
    default_artifact_root = VM_HOME / "pantheon-ci-deploy/release-artifacts"
    if effective_artifact_root != default_artifact_root:
        run_driver_fn = run_driver_fn.replace(
            str(default_artifact_root / "controllers"),
            str(effective_artifact_root / "controllers"),
            1,
        )
    driver_path = str(effective_artifact_root / "controllers" / current_controller_sha / IMPLEMENTATIONS[0])
    driver_sha256 = digest(implementations[IMPLEMENTATIONS[0]])
    library_sha256 = digest(implementations[IMPLEMENTATIONS[1]])
    install_payload = {
        "root": str(effective_artifact_root),
        "source": str(effective_source_repo),
        "controller_sha": current_controller_sha,
        "previous_backend_sha": identity["previous_backend_sha"],
        "files": {name: {"base64": base64.b64encode(raw).decode(), "sha256": digest(raw)}
                  for name, raw in implementations.items()},
    }
    install_failure = failure_record(subprocess.CalledProcessError(1, []), "install")
    install_failure["exit_code"] = 0
    failure_format = json.dumps(install_failure, sort_keys=True).replace('"exit_code": 0', '"exit_code": %d') + "\n"

    def _env_or(*keys: str, default: str = "") -> str:
        for key in keys:
            value = env.get(key)
            if value is not None and value != "":
                return value
        return default

    tenant_id = _env_or("PANTHEON_DEV_BFF_TENANT_ID", "DEV_BFF_TENANT_ID", default="tenant-dev")
    mgmt_db_user = _env_or("PANTHEON_MANAGEMENT_AI_DB_USER", "DEV_MANAGEMENT_AI_DB_USER", default="pantheon_management_ai")
    mgmt_db_password = _env_or("PANTHEON_MANAGEMENT_AI_DB_PASSWORD", "DEV_MANAGEMENT_AI_DB_PASSWORD", default="pantheon_management_ai_dev")
    mgmt_db_name = _env_or("PANTHEON_MANAGEMENT_AI_DB_NAME", "DEV_MANAGEMENT_AI_DB_NAME", default="pantheon")
    mgmt_database_url = _env_or(
        "MANAGEMENT_AI_DATABASE_URL",
        "DEV_MANAGEMENT_AI_DATABASE_URL",
        default=f"postgresql://{mgmt_db_user}:{mgmt_db_password}@postgres:5432/{mgmt_db_name}",
    )
    collector_host = _env_or("PANTHEON_COLLECTOR_HOST", default="")
    reconciliation_drift_url = _env_or("RECONCILIATION_DRIFT_URL", default="http://reconciliation-drift-svc:8102")

    exports = {
        "HOME": _env_or("HOME", default=str(effective_source_repo.parent)),
        "PANTHEON_DEPLOY_ENV": "dev",
        "PANTHEON_DEPLOY_COMPONENT": "bff",
        "PANTHEON_DEPLOY_PROJECT_ID": _env_or("GCP_DEPLOY_PROJECT_ID", default="pantheon-dev-20260902"),
        "PANTHEON_DEPLOY_SHA": identity["previous_backend_sha"],
        "PANTHEON_DEV_ROLLBACK_BACKEND_SHA": identity["previous_backend_sha"],
        "PANTHEON_DEV_ARTIFACT_RESTORE": "true",
        "PANTHEON_DEV_ARTIFACT_SCOPE": "stack",
        "PANTHEON_DEV_ARTIFACT_TARGET": "baseline",
        "PANTHEON_DEV_ARTIFACT_DRIVER_CONTROLLER_SHA": current_controller_sha,
        "PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA": identity["controller_sha"],
        "PANTHEON_DEV_ARTIFACT_DRIVER_PATH": driver_path,
        "PANTHEON_DEV_ARTIFACT_DRIVER_SHA256": driver_sha256,
        "PANTHEON_DEV_ARTIFACT_LIBRARY_SHA256": library_sha256,
        "PANTHEON_DEV_ARTIFACT_MANIFEST_PATH": manifest_path,
        "PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256": manifest_sha256,
        "PANTHEON_DEV_ARTIFACT_COMPOSE_FILE": compose_file,
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPOSE_FILE": _env_or("PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPOSE_FILE", default=""),
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_ID": identity["candidate_id"],
        "PANTHEON_DEV_ARTIFACT_RUN_ID": identity["run_id"],
        "PANTHEON_DEV_ARTIFACT_ATTEMPT": identity["attempt"],
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA": identity["candidate_backend_sha"],
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_FRONTEND_SHA": identity["candidate_frontend_sha"],
        "PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA": identity["previous_backend_sha"],
        "PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA": identity["previous_frontend_sha"],
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_PATH": candidate_image_manifest_path,
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256": candidate_image_manifest_sha256,
        "PANTHEON_DEV_ARTIFACT_FE_MANIFEST_SHA256": _env_or("PANTHEON_DEV_ARTIFACT_FE_MANIFEST_SHA256", default=""),
        "PANTHEON_DEV_ARTIFACT_FE_DIST_SHA256": _env_or("PANTHEON_DEV_ARTIFACT_FE_DIST_SHA256", default=""),
        "PANTHEON_DEV_ARTIFACT_FE_TARGET": _env_or("PANTHEON_DEV_ARTIFACT_FE_TARGET", default=""),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID": _env_or("PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID", default=""),
        "PANTHEON_DEV_BFF_PUBLIC_HOST": _env_or("PANTHEON_DEV_BFF_PUBLIC_HOST", "DEV_BFF_PUBLIC_HOST", default="api.dev.mvl-cap.tw"),
        "PANTHEON_DEV_FE_PUBLIC_HOST": _env_or("PANTHEON_DEV_FE_PUBLIC_HOST", "DEV_FE_PUBLIC_HOST", default="app.dev.mvl-cap.tw"),
        "PANTHEON_DEV_BFF_AUTH_STUB": _env_or("PANTHEON_DEV_BFF_AUTH_STUB", "DEV_BFF_AUTH_STUB", default="false"),
        "PANTHEON_DEV_BFF_AUTH_MODE": _env_or("PANTHEON_DEV_BFF_AUTH_MODE", "DEV_BFF_AUTH_MODE", default="strict"),
        "PANTHEON_DEV_BFF_AUTH_READINESS_TIMEOUT_SECONDS": _env_or("PANTHEON_DEV_BFF_AUTH_READINESS_TIMEOUT_SECONDS", "DEV_BFF_AUTH_READINESS_TIMEOUT_SECONDS", default="120"),
        "PANTHEON_DEV_BFF_AUTH_READINESS_POLL_INTERVAL_SECONDS": _env_or("PANTHEON_DEV_BFF_AUTH_READINESS_POLL_INTERVAL_SECONDS", "DEV_BFF_AUTH_READINESS_POLL_INTERVAL_SECONDS", default="2"),
        "PANTHEON_DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS": _env_or("PANTHEON_DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS", "DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS", default="300"),
        "PANTHEON_DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED": "false",
        "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": _env_or("PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED", "DEV_PAPER_PRINCIPALS_AUTHORIZED", default="false"),
        "PANTHEON_DEV_CAPITAL_JWT_SECRET": _env_or("PANTHEON_DEV_CAPITAL_JWT_SECRET", "DEV_BFF_JWT_SECRET", default=""),
        "PANTHEON_DEV_BFF_CORS_ORIGINS": _env_or("PANTHEON_DEV_BFF_CORS_ORIGINS", "DEV_BFF_CORS_ORIGINS", "DEV_BFF_CANONICAL_CORS_ORIGIN", default="https://app.dev.mvl-cap.tw"),
        "PANTHEON_DEV_PAPER_EXPRESSION_LAYER": _env_or("PANTHEON_DEV_PAPER_EXPRESSION_LAYER", "DEV_PAPER_EXPRESSION_LAYER", default="off"),
        "PANTHEON_DEV_EVOLUTION_AUTO_CONSUMER_ENABLED": _env_or("PANTHEON_DEV_EVOLUTION_AUTO_CONSUMER_ENABLED", "DEV_EVOLUTION_AUTO_CONSUMER_ENABLED", "EVOLUTION_AUTO_CONSUMER_ENABLED", default="false"),
        "PANTHEON_DEV_L2_EXTRACTION_ENABLED": _env_or("PANTHEON_DEV_L2_EXTRACTION_ENABLED", "DEV_L2_EXTRACTION_ENABLED", default="false"),
        "PANTHEON_DEV_L2_EXTRACTION_DAILY_CALL_CAP": _env_or("PANTHEON_DEV_L2_EXTRACTION_DAILY_CALL_CAP", "DEV_L2_EXTRACTION_DAILY_CALL_CAP", default="400"),
        "PANTHEON_DEV_MEMORY_LLM_BRIDGE_ENABLED": _env_or("PANTHEON_DEV_MEMORY_LLM_BRIDGE_ENABLED", "DEV_MEMORY_LLM_BRIDGE_ENABLED", default="false"),
        "PANTHEON_DEV_MEMORY_LLM_BRIDGE_DAILY_BUDGET": _env_or("PANTHEON_DEV_MEMORY_LLM_BRIDGE_DAILY_BUDGET", "DEV_MEMORY_LLM_BRIDGE_DAILY_BUDGET", default="500"),
        "PANTHEON_MEMORY_LLM_BRIDGE_TOKEN_FILE": _env_or("PANTHEON_MEMORY_LLM_BRIDGE_TOKEN_FILE", default=str(effective_source_repo.parent / ".pantheon" / "memory-llm-bridge.token")),
        "PANTHEON_DEV_PERSONA_EVALUATOR_PAPER_POOL_ID": _env_or("PANTHEON_DEV_PERSONA_EVALUATOR_PAPER_POOL_ID", "DEV_PERSONA_EVALUATOR_PAPER_POOL_ID", "PERSONA_EVALUATOR_PAPER_POOL_ID", default="pool-paper-default"),
        "PANTHEON_DEV_PERSONA_RANKING_TOKEN_FILE": _env_or("PANTHEON_DEV_PERSONA_RANKING_TOKEN_FILE", "DEV_PERSONA_RANKING_TOKEN_FILE", "PERSONA_RANKING_TOKEN_FILE", default="/run/pantheon-principals/PERSONA_RANKING_TOKEN"),
        "PANTHEON_DEV_PERSONA_ALLOCATION_TOKEN_FILE": _env_or("PANTHEON_DEV_PERSONA_ALLOCATION_TOKEN_FILE", "DEV_PERSONA_ALLOCATION_TOKEN_FILE", "PERSONA_ALLOCATION_TOKEN_FILE", default="/run/pantheon-principals/PERSONA_ALLOCATION_TOKEN"),
        "PANTHEON_DEV_SHADOW_REPLAY_AGENT_ID": _env_or("PANTHEON_DEV_SHADOW_REPLAY_AGENT_ID", "DEV_SHADOW_REPLAY_AGENT_ID", "PANTHEON_SHADOW_REPLAY_AGENT_ID", default=""),
        "PANTHEON_DEV_SHADOW_REPLAY_POLICY_URL": _env_or("PANTHEON_DEV_SHADOW_REPLAY_POLICY_URL", "DEV_SHADOW_REPLAY_POLICY_URL", "PANTHEON_SHADOW_REPLAY_POLICY_URL", default=""),
        "PANTHEON_DEV_BFF_JWT_SECRET": _env_or("PANTHEON_DEV_BFF_JWT_SECRET", "DEV_BFF_JWT_SECRET", default=""),
        "PANTHEON_DEV_BFF_JWT_ISSUER": _env_or("PANTHEON_DEV_BFF_JWT_ISSUER", "DEV_BFF_JWT_ISSUER", default="pantheon-dev"),
        "PANTHEON_DEV_BFF_JWT_AUDIENCE": _env_or("PANTHEON_DEV_BFF_JWT_AUDIENCE", "DEV_BFF_JWT_AUDIENCE", default="bff-operators"),
        "PANTHEON_DEV_BFF_JWKS_URI": _env_or("PANTHEON_DEV_BFF_JWKS_URI", "DEV_BFF_JWKS_URI", default=""),
        "PANTHEON_DEV_BFF_OIDC_DISCOVERY_URL": _env_or("PANTHEON_DEV_BFF_OIDC_DISCOVERY_URL", "DEV_BFF_OIDC_DISCOVERY_URL", default=""),
        "PANTHEON_DEV_BFF_OIDC_ISSUER": _env_or("PANTHEON_DEV_BFF_OIDC_ISSUER", "DEV_BFF_OIDC_ISSUER", default=""),
        "PANTHEON_DEV_BFF_OIDC_AUDIENCE": _env_or("PANTHEON_DEV_BFF_OIDC_AUDIENCE", "DEV_BFF_OIDC_AUDIENCE", default=""),
        "PANTHEON_DEV_BFF_OIDC_CLIENT_ID": _env_or("PANTHEON_DEV_BFF_OIDC_CLIENT_ID", "DEV_BFF_OIDC_CLIENT_ID", default=""),
        "PANTHEON_DEV_BFF_OIDC_CLIENT_SECRET": _env_or("PANTHEON_DEV_BFF_OIDC_CLIENT_SECRET", "DEV_BFF_OIDC_CLIENT_SECRET", default=""),
        "PANTHEON_DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID": _env_or("PANTHEON_DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID", "DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID", default="pantheon-dev-viewer-v1"),
        "PANTHEON_DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET": _env_or("PANTHEON_DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET", "DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET", default=""),
        "PANTHEON_DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID": _env_or("PANTHEON_DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID", "DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID", default="pantheon-dev-approver-v1"),
        "PANTHEON_DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET": _env_or("PANTHEON_DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET", "DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET", default=""),
        "PANTHEON_DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID": _env_or("PANTHEON_DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID", "DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID", default="pantheon-dev-risk-owner-v1"),
        "PANTHEON_DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET": _env_or("PANTHEON_DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET", "DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET", default=""),
        "PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID": _env_or("PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID", "DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID", default="pantheon-dev-operator-a-v1"),
        "PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET": _env_or("PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET", "DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET", default=""),
        "PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID": _env_or("PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID", "DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID", default="pantheon-dev-operator-b-v1"),
        "PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET": _env_or("PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET", "DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET", default=""),
        "PANTHEON_DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_ID": _env_or("PANTHEON_DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_ID", "DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_ID", default="pantheon-dev-admin-test"),
        "PANTHEON_DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_SECRET": _env_or("PANTHEON_DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_SECRET", "DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_SECRET", default=""),
        "PANTHEON_DEV_BFF_MFA_REQUIRED": _env_or("PANTHEON_DEV_BFF_MFA_REQUIRED", "DEV_BFF_MFA_REQUIRED", default="false"),
        "PANTHEON_DEV_BFF_MFA_CLAIMS": _env_or("PANTHEON_DEV_BFF_MFA_CLAIMS", "DEV_BFF_MFA_CLAIMS", default="amr,acr,mfa,mfa_verified,firebase.sign_in_second_factor"),
        "PANTHEON_DEV_BFF_MFA_VALUES": _env_or("PANTHEON_DEV_BFF_MFA_VALUES", "DEV_BFF_MFA_VALUES", default="true,1,yes,mfa,otp,totp,webauthn"),
        "PANTHEON_DEV_BFF_REQUIRE_EMAIL_VERIFIED": _env_or("PANTHEON_DEV_BFF_REQUIRE_EMAIL_VERIFIED", "DEV_BFF_REQUIRE_EMAIL_VERIFIED", default="true"),
        "PANTHEON_DEV_BFF_ROLE_CLAIMS": _env_or("PANTHEON_DEV_BFF_ROLE_CLAIMS", "DEV_BFF_ROLE_CLAIMS", default="roles,role"),
        "PANTHEON_DEV_BFF_ROLE_MAP": _env_or("PANTHEON_DEV_BFF_ROLE_MAP", "DEV_BFF_ROLE_MAP", default=""),
        "PANTHEON_DEV_BFF_ROLE_MAP_MODE": _env_or("PANTHEON_DEV_BFF_ROLE_MAP_MODE", "DEV_BFF_ROLE_MAP_MODE", default="passthrough"),
        "PANTHEON_DEV_BFF_DEFAULT_ROLE": _env_or("PANTHEON_DEV_BFF_DEFAULT_ROLE", "DEV_BFF_DEFAULT_ROLE", default="viewer"),
        "PANTHEON_DEV_BFF_TENANT_ID": tenant_id,
        "PANTHEON_DEV_BFF_ALLOWED_TENANTS": _env_or("PANTHEON_DEV_BFF_ALLOWED_TENANTS", "DEV_BFF_ALLOWED_TENANTS", default=f"{tenant_id},pantheon-dev"),
        "PANTHEON_ASSISTANT_KERNEL_ENABLED": _env_or("PANTHEON_ASSISTANT_KERNEL_ENABLED", "DEV_ASSISTANT_KERNEL_ENABLED", default="true"),
        "PANTHEON_ASSISTANT_CONTROL_MODE_STORE_PATH": _env_or("PANTHEON_ASSISTANT_CONTROL_MODE_STORE_PATH", "DEV_ASSISTANT_CONTROL_MODE_STORE_PATH", default="/data/bff/assistant-control-mode.json"),
        "PANTHEON_ASSISTANT_CONTROL_PASSPHRASE_HASH": _env_or("PANTHEON_ASSISTANT_CONTROL_PASSPHRASE_HASH", "DEV_ASSISTANT_CONTROL_PASSPHRASE_HASH", default=""),
        "PANTHEON_ASSISTANT_CONTROL_IDLE_TTL_SECONDS": _env_or("PANTHEON_ASSISTANT_CONTROL_IDLE_TTL_SECONDS", "DEV_ASSISTANT_CONTROL_IDLE_TTL_SECONDS", default="300"),
        "PANTHEON_BFF_STUB_CAPABILITIES": _env_or("PANTHEON_BFF_STUB_CAPABILITIES", "DEV_BFF_STUB_CAPABILITIES", default="assistant.kernel.debug,assistant.kernel.repair"),
        "PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN": _env_or("PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN", "DEV_OPENCLAW_ADAPTER_SERVICE_TOKEN", default=""),
        "PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED": _env_or("PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED", "DEV_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED", default="true"),
        "PANTHEON_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN": _env_or("PANTHEON_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN", "DEV_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN", default=""),
        "PANTHEON_OPENCLAW_ANTHROPIC_API_KEY": _env_or("PANTHEON_OPENCLAW_ANTHROPIC_API_KEY", "DEV_OPENCLAW_ANTHROPIC_API_KEY", default=""),
        "PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID": _env_or("PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID", "DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID", default=""),
        "MANAGEMENT_AI_STORE_BACKEND": _env_or("MANAGEMENT_AI_STORE_BACKEND", "DEV_MANAGEMENT_AI_STORE_BACKEND", default="postgres"),
        "MANAGEMENT_AI_STORE_SCHEMA": _env_or("MANAGEMENT_AI_STORE_SCHEMA", "DEV_MANAGEMENT_AI_STORE_SCHEMA", default="management_ai"),
        "MANAGEMENT_AI_STORE_DSN": _env_or("MANAGEMENT_AI_STORE_DSN", default=""),
        "MANAGEMENT_AI_DATABASE_URL": mgmt_database_url,
        "AGORA_PRIVATE_CONTENT_DEV_KEK": _env_or("AGORA_PRIVATE_CONTENT_DEV_KEK", "DEV_AGORA_PRIVATE_CONTENT_DEV_KEK", default=""),
        "PANTHEON_MGMT_AI_ATTACH_BUCKET": _env_or("PANTHEON_MGMT_AI_ATTACH_BUCKET", "DEV_MANAGEMENT_AI_ATTACH_BUCKET", default=""),
        "PANTHEON_MGMT_AI_ATTACH_LOCATION": _env_or("PANTHEON_MGMT_AI_ATTACH_LOCATION", "DEV_MANAGEMENT_AI_ATTACH_LOCATION", default="asia-east1"),
        "PANTHEON_MANAGEMENT_AI_DB_USER": mgmt_db_user,
        "PANTHEON_MANAGEMENT_AI_DB_PASSWORD": mgmt_db_password,
        "PANTHEON_MANAGEMENT_AI_DB_NAME": mgmt_db_name,
        "PANTHEON_MANAGEMENT_AI_APP_DB_USER": _env_or("PANTHEON_MANAGEMENT_AI_APP_DB_USER", "DEV_APP_DB_USER", "PANTHEON_APP_DB_USER", default="pantheon_app"),
        "RECONCILIATION_DRIFT_STORE_BACKEND": _env_or("RECONCILIATION_DRIFT_STORE_BACKEND", "DEV_RECONCILIATION_DRIFT_STORE_BACKEND", default="postgres"),
        "RECONCILIATION_DRIFT_STORE_DSN": _env_or("RECONCILIATION_DRIFT_STORE_DSN", "DEV_RECONCILIATION_DRIFT_STORE_DSN", default="postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon"),
        "RECONCILIATION_DRIFT_URL": reconciliation_drift_url,
        "PANTHEON_RECONCILIATION_DRIFT_API_URL": _env_or("PANTHEON_RECONCILIATION_DRIFT_API_URL", default=reconciliation_drift_url),
        "RECONCILIATION_DRIFT_AUTH_TOKEN": _env_or("RECONCILIATION_DRIFT_AUTH_TOKEN", default="pantheon-local-reconciliation-drift-service"),
        "FINMIND_API_TOKEN": _env_or("FINMIND_API_TOKEN", default=""),
        "PANTHEON_COLLECTOR_HOST": collector_host,
        "PANTHEON_COLLECTOR_BUNDLE_TOKEN": _env_or("PANTHEON_COLLECTOR_BUNDLE_TOKEN", default=""),
        "PANTHEON_EXTERNAL_EGRESS": "allowlist" if collector_host else "deny",
        "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS": collector_host,
    }
    for key in (
        "MEMORY_INDEX_POSTGRES_PASSWORD",
        "HINDSIGHT_API_KEY",
        "HINDSIGHT_RETAIN_LLM_PROVIDER",
        "HINDSIGHT_RETAIN_LLM_MODEL",
        "HINDSIGHT_RETAIN_LLM_API_KEY",
        "HINDSIGHT_CONSOLIDATION_LLM_PROVIDER",
        "HINDSIGHT_CONSOLIDATION_LLM_MODEL",
        "HINDSIGHT_CONSOLIDATION_LLM_API_KEY",
        "HINDSIGHT_REFLECT_LLM_PROVIDER",
        "HINDSIGHT_REFLECT_LLM_MODEL",
        "HINDSIGHT_REFLECT_LLM_API_KEY",
        "HINDSIGHT_MENTAL_MODEL_REFRESH_LLM_PROVIDER",
        "HINDSIGHT_MENTAL_MODEL_REFRESH_LLM_MODEL",
        "HINDSIGHT_MENTAL_MODEL_REFRESH_LLM_API_KEY",
    ):
        if key in env:
            exports[key] = env[key]
    export_line = "export " + " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted(exports.items()))
    install_b64 = base64.b64encode(encoded(install_payload)).decode()
    body = (
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "umask 077\n"
        f"{export_line}\n"
        "info() { echo \"[remote-deploy] $*\"; }\n"
        "error() { echo \"[remote-deploy] ERROR: $*\" >&2; exit 1; }\n"
        f"if python3 -c {shlex.quote(INSTALLER)} 2>/dev/null <<'INSTALL_ARTIFACT_PAYLOAD'\n"
        f"{install_b64}\n"
        "INSTALL_ARTIFACT_PAYLOAD\n"
        "then :\n"
        "else\n"
        "  rc=$?\n"
        f"  printf {shlex.quote(failure_format)} \"$rc\" >&2\n"
        "  exit \"$rc\"\n"
        "fi\n"
        f"{memory_fn}\n"
        f"{runtime_fn}\n"
        f"{run_driver_fn}\n"
        "artifact_readback=\"$(run_dev_artifact_driver restore)\" || exit $?\n"
        "printf 'PANTHEON_ARTIFACT_READBACK_V1 %s\\n' \"${artifact_readback}\"\n"
    )
    return body.encode("utf-8")


def _read_steady_state(path: Path | None) -> list | None:
    if path is None:
        return None
    return json.loads(_read_regular_file(path, 1024 * 1024), object_pairs_hook=unique_object)


def execute_restore_accepted_baseline(
    *,
    baseline_path: Path,
    expected_baseline_sha256: str,
    candidate_receipt_path: Path,
    deployment_manifest_path: Path,
    bff_version_path: Path,
    repo_root: Path,
    output_readback_path: Path,
    env: dict[str, str] | None = None,
    is_ancestor=None,
    guarded_runner=None,
    steady_state_path: Path | None = None,
) -> dict:
    environment = dict(os.environ if env is None else env)
    matches(expected_baseline_sha256, r"[0-9a-f]{64}")
    baseline_raw = _read_regular_file(baseline_path, 1024 * 1024)
    if hashlib.sha256(baseline_raw).hexdigest() != expected_baseline_sha256:
        raise CaptureError("baseline file digest differs from expected manifest_sha256")
    baseline_manifest = json.loads(baseline_raw, object_pairs_hook=unique_object)
    if not isinstance(baseline_manifest, dict) or not isinstance(baseline_manifest.get("identity"), dict):
        raise CaptureError("baseline manifest is invalid")
    identity = dict(baseline_manifest["identity"])
    folder = ARTIFACT_ROOT / f"baseline-{identity.get('run_id', '')}-{identity.get('attempt', '')}-{identity.get('candidate_id', '')}"
    sealed, outputs = seal_result(encoded({
        "manifest_path": str(folder / "manifest.json"),
        "manifest_sha256": expected_baseline_sha256,
        "manifest": baseline_manifest,
    }), identity)
    if sealed != baseline_raw:
        raise CaptureError("baseline bytes differ from sealed bytes")

    deployment_manifest = json.loads(_read_regular_file(deployment_manifest_path, 65536), object_pairs_hook=unique_object)
    bff_version = json.loads(_read_regular_file(bff_version_path, 65536), object_pairs_hook=unique_object)
    expected_bff_url = environment.get("DEV_BFF_URL")
    verify_restore_accepted_baseline_preconditions(
        baseline_manifest=baseline_manifest,
        deployment_manifest=deployment_manifest,
        bff_version=bff_version,
        repo_root=repo_root,
        expected_bff_url=expected_bff_url,
        is_ancestor=is_ancestor,
        steady_services=_read_steady_state(steady_state_path),
    )

    candidate_raw = _read_regular_file(candidate_receipt_path, 65536)
    candidate_sha256, candidate_receipt = verify_candidate_files(
        {"candidate-receipt.json": candidate_raw},
        run_id=identity["run_id"],
        attempt=identity["attempt"],
        baseline_manifest=baseline_manifest,
        baseline_manifest_sha256=expected_baseline_sha256,
    )

    if not repo_root.is_absolute() or repo_root.resolve() != repo_root or not repo_root.is_dir():
        raise CaptureError("controller checkout is not canonical")
    current_controller_sha = environment.get("PANTHEON_CURRENT_CONTROLLER_SHA", "").strip()
    if not current_controller_sha:
        current_controller_sha = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True, timeout=15,
        ).stdout.strip()
    matches(current_controller_sha, r"[0-9a-f]{40}")
    implementations = {name: read_implementation(repo_root, name, current_controller_sha)
                       for name in IMPLEMENTATIONS}
    compose_raw = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{identity['previous_backend_sha']}:docker-compose.yml"],
        check=True, capture_output=True, timeout=30,
    ).stdout
    if digest(compose_raw) != baseline_manifest["compose_sha256"]:
        raise CaptureError("prior Compose blob differs from baseline manifest compose_sha256")

    compose_file = str(ARTIFACT_ROOT / "compose" / identity["previous_backend_sha"] / "docker-compose.yml")
    driver_path = str(ARTIFACT_ROOT / "controllers" / current_controller_sha / IMPLEMENTATIONS[0])
    library_path = str(ARTIFACT_ROOT / "controllers" / current_controller_sha / IMPLEMENTATIONS[1])
    driver_sha256 = digest(implementations[IMPLEMENTATIONS[0]])
    library_sha256 = digest(implementations[IMPLEMENTATIONS[1]])
    remote_script = build_restore_remote_script(
        repo_root=repo_root,
        current_controller_sha=current_controller_sha,
        implementations=implementations,
        identity=identity,
        manifest_path=outputs["manifest_path"],
        manifest_sha256=expected_baseline_sha256,
        candidate_image_manifest_path=candidate_receipt["candidate_image_manifest_path"],
        candidate_image_manifest_sha256=candidate_sha256,
        compose_file=compose_file,
        env=environment,
    )

    if guarded_runner is None:
        ssh_helper = repo_root / "scripts" / "dev_vm_ssh.sh"
        guarded_exec = repo_root / "scripts" / "dev_remote_guarded_exec.py"

        def _default_guarded_runner(script_bytes: bytes) -> subprocess.CompletedProcess[bytes]:
            with tempfile.TemporaryDirectory(dir=environment.get("RUNNER_TEMP") or "/tmp",
                                            prefix="pantheon-restore-") as temp_dir:
                temp_path = Path(temp_dir)
                os.chmod(temp_path, 0o700)
                script_file = temp_path / "remote.sh"
                private_write(script_file, script_bytes)
                deadline = str(environment.get("DEV_DEPLOY_DEADLINE_SECONDS", "1500"))
                return subprocess.run(
                    [sys.executable, str(guarded_exec),
                     "--ssh-helper", str(ssh_helper),
                     "--script-file", str(script_file),
                     "--deadline-seconds", deadline],
                    env=environment,
                    capture_output=True,
                )

        runner_fn = _default_guarded_runner
    else:
        runner_fn = guarded_runner

    restore_proc = runner_fn(remote_script)
    combined_log = (restore_proc.stdout or b"") + b"\n" + (restore_proc.stderr or b"")
    if restore_proc.returncode != 0:
        with tempfile.TemporaryDirectory(prefix="pantheon-restore-fail-") as fail_dir:
            fail_path = Path(fail_dir)
            os.chmod(fail_path, 0o700)
            log_file = fail_path / "transport.log"
            private_write(log_file, combined_log)
            summary_env = environment.get("GITHUB_STEP_SUMMARY")
            summary_path = Path(summary_env) if summary_env else None
            mixed = mixed_summary(log_file, summary_path=summary_path)
        failure = remote_failure_record(restore_proc.stderr or b"") or remote_failure_record(restore_proc.stdout or b"")
        reason = None
        if isinstance(failure, dict):
            sc = failure.get("source_compatibility")
            if isinstance(sc, dict) and isinstance(sc.get("reason"), str):
                reason = sc["reason"]
            else:
                reason = f"{failure.get('failure_stage', 'restore')}:{failure.get('failure_kind', 'unknown')}@{failure.get('failure_location', 'unknown')}"
        msg = f"whole-stack baseline restore failed ({reason or f'exit {restore_proc.returncode}'})"
        if isinstance(failure, dict):
            print(json.dumps(failure, sort_keys=True), file=sys.stderr)
        raise RestoreExecutionError(
            msg,
            failure=failure,
            mixed=mixed,
            exit_code=failure["exit_code"] if isinstance(failure, dict) else restore_proc.returncode,
        )

    lines = (restore_proc.stdout or b"").splitlines()
    records = [line for line in lines if line.startswith(READBACK_PREFIX)]
    if len(records) != 1 or len(records[0]) > 65536:
        raise CaptureError("exactly one bounded typed artifact readback is required")
    if any(b"PANTHEON_ARTIFACT_READBACK_V1" in line and line not in records for line in lines):
        raise CaptureError("artifact readback framing is invalid")
    readback_value = json.loads(records[0][len(READBACK_PREFIX):], object_pairs_hook=unique_object)
    evidence = {
        "identity": identity,
        "baseline": baseline_manifest,
        "candidate": candidate_receipt,
        "target": "baseline",
        "exports": {
            ENV_PREFIX + "OPERATION": "restore",
            ENV_PREFIX + "SCOPE": "stack",
            ENV_PREFIX + "TARGET": "baseline",
            ENV_PREFIX + "MANIFEST_PATH": outputs["manifest_path"],
            ENV_PREFIX + "MANIFEST_SHA256": expected_baseline_sha256,
            ENV_PREFIX + "DRIVER_PATH": driver_path,
            ENV_PREFIX + "DRIVER_SHA256": driver_sha256,
            ENV_PREFIX + "LIBRARY_PATH": library_path,
            ENV_PREFIX + "LIBRARY_SHA256": library_sha256,
        },
    }
    validate_readback(readback_value, evidence, "restore")
    if (readback_value.get("stack", {}).get("scope") != "stack" or
        readback_value.get("public", {}).get("source_sha") != identity["previous_backend_sha"] or
        readback_value.get("frontend") != baseline_manifest["frontend"]):
        raise CaptureError("restored readback does not match accepted baseline pair and frontend manifest")
    output_readback_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_write(output_readback_path, encoded(readback_value))
    return readback_value


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("fetch", "verify-preconditions", "verify-steady-state", "verify-roundtrip-steady-state", "verify-restart-loop", "restore-accepted-baseline"), default="fetch")
    parser.add_argument("--kind", choices=tuple(FILES))
    parser.add_argument("--artifact-id")
    parser.add_argument("--artifact-sha256")
    parser.add_argument("--run-id")
    parser.add_argument("--attempt", default="1")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--baseline-file", type=Path)
    parser.add_argument("--expected-baseline-sha256")
    parser.add_argument("--candidate-receipt-file", type=Path)
    parser.add_argument("--candidate-steady-state-file", type=Path)
    parser.add_argument("--roundtrip-leg", choices=("candidate", "baseline", "final"))
    parser.add_argument("--deployment-json-file", type=Path)
    parser.add_argument("--bff-version-file", type=Path)
    parser.add_argument("--steady-state-file", type=Path)
    parser.add_argument("--steady-state-second-file", type=Path)
    parser.add_argument("--sample-gap-seconds", type=int, default=0)
    parser.add_argument("--repo-root", type=Path)
    parser.add_argument("--output-readback", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.mode == "fetch":
            if not args.kind or not args.run_id or args.output_dir is None:
                raise CaptureError("fetch mode requires --kind, --run-id, and --output-dir")
            result = fetch(kind=args.kind, artifact_id=args.artifact_id, expected_digest=args.artifact_sha256,
                           run_id=args.run_id, attempt=args.attempt, output_dir=args.output_dir)
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.mode == "verify-restart-loop":
            # Two samples at least 90 s apart; restart growth, OOMKilled or a
            # restarting state is an unhealthy stack (same path as a stopped service).
            if args.steady_state_file is None or args.steady_state_second_file is None:
                raise CaptureError("verify-restart-loop requires --steady-state-file and --steady-state-second-file")
            if args.sample_gap_seconds < 90:
                raise CaptureError("verify-restart-loop requires --sample-gap-seconds >= 90")
            loops = steady_service_restart_loop(_read_steady_state(args.steady_state_file),
                                                _read_steady_state(args.steady_state_second_file))
            print(json.dumps({"steady_service_restart_loop": loops, "sample_gap_seconds": args.sample_gap_seconds}, sort_keys=True))
            if loops:
                print("[dev-artifact] ERROR: steady_service_restart_loop: " + ", ".join(sorted(loops)), file=sys.stderr)
                return 76
            return 0
        if args.mode == "verify-roundtrip-steady-state":
            if (not args.roundtrip_leg or args.baseline_file is None or
                    args.candidate_receipt_file is None or args.steady_state_file is None):
                raise CaptureError(
                    "verify-roundtrip-steady-state requires --roundtrip-leg, --baseline-file, "
                    "--candidate-receipt-file, and --steady-state-file"
                )
            if args.roundtrip_leg != "candidate" and args.candidate_steady_state_file is None:
                raise CaptureError("baseline and final roundtrip legs require --candidate-steady-state-file")
            baseline_manifest = json.loads(_read_regular_file(args.baseline_file, 1024 * 1024), object_pairs_hook=unique_object)
            candidate_receipt = json.loads(_read_regular_file(args.candidate_receipt_file, 65536), object_pairs_hook=unique_object)
            observed_rows = parse_stack_rows(_read_regular_file(args.steady_state_file, 1024 * 1024))
            candidate_expectation = (
                json.loads(_read_regular_file(args.candidate_steady_state_file, 1024 * 1024), object_pairs_hook=unique_object)
                if args.candidate_steady_state_file is not None else None
            )
            result = verify_roundtrip_steady_state(
                leg=args.roundtrip_leg,
                baseline_manifest=baseline_manifest,
                candidate_receipt=candidate_receipt,
                observed_rows=observed_rows,
                candidate_expectation=candidate_expectation,
            )
            if args.output_readback is not None:
                args.output_readback.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                private_write(args.output_readback, encoded(result))
            print(json.dumps(result, sort_keys=True))
            if not result["passed"]:
                detail = ", ".join(f"{s} ({r})" for s, r in sorted(result["faults"].items()))
                print(f"[dev-artifact-roundtrip] ERROR: steady_service_incomplete ({args.roundtrip_leg}): {detail}", file=sys.stderr)
                return 75
            return 0
        if args.mode == "verify-steady-state":
            # Completeness check run after a restore: every steady baseline
            # service must be running on its baseline image. Drift exits non-zero.
            if args.baseline_file is None or args.steady_state_file is None:
                raise CaptureError("verify-steady-state requires --baseline-file and --steady-state-file")
            baseline_manifest = json.loads(_read_regular_file(args.baseline_file, 1024 * 1024), object_pairs_hook=unique_object)
            drift = steady_service_drift(baseline_manifest, _read_steady_state(args.steady_state_file))
            print(json.dumps({"steady_service_drift": drift}, sort_keys=True))
            if drift:
                print("[dev-artifact-restore] ERROR: steady_service_incomplete: " + ", ".join(sorted(drift)), file=sys.stderr)
                return 75
            return 0
        if args.mode == "verify-preconditions":
            if (args.baseline_file is None or args.deployment_json_file is None or
                args.bff_version_file is None or args.repo_root is None):
                raise CaptureError("verify-preconditions requires --baseline-file, --deployment-json-file, --bff-version-file, and --repo-root")
            baseline_manifest = json.loads(_read_regular_file(args.baseline_file, 1024 * 1024), object_pairs_hook=unique_object)
            deployment_manifest = json.loads(_read_regular_file(args.deployment_json_file, 65536), object_pairs_hook=unique_object)
            bff_version = json.loads(_read_regular_file(args.bff_version_file, 65536), object_pairs_hook=unique_object)
            summary = verify_restore_accepted_baseline_preconditions(
                baseline_manifest=baseline_manifest,
                deployment_manifest=deployment_manifest,
                bff_version=bff_version,
                repo_root=args.repo_root,
                expected_bff_url=os.environ.get("DEV_BFF_URL"),
                steady_services=_read_steady_state(args.steady_state_file),
            )
            print(json.dumps(summary, sort_keys=True))
            return 0
        if (args.baseline_file is None or not args.expected_baseline_sha256 or
            args.candidate_receipt_file is None or args.deployment_json_file is None or
            args.bff_version_file is None or args.repo_root is None or args.output_readback is None):
            raise CaptureError("restore-accepted-baseline requires all input and output file arguments")
        readback = execute_restore_accepted_baseline(
            baseline_path=args.baseline_file,
            expected_baseline_sha256=args.expected_baseline_sha256,
            candidate_receipt_path=args.candidate_receipt_file,
            deployment_manifest_path=args.deployment_json_file,
            bff_version_path=args.bff_version_file,
            repo_root=args.repo_root,
            output_readback_path=args.output_readback,
            steady_state_path=args.steady_state_file,
        )
        print(json.dumps(readback, sort_keys=True))
        return 0
    except RestoreExecutionError as error:
        print(f"[dev-artifact-restore] ERROR: {error}", file=sys.stderr)
        return error.exit_code
    except (CaptureError, OSError, ValueError, TypeError, subprocess.SubprocessError, zipfile.BadZipFile, zlib.error) as error:
        if args.mode == "fetch":
            print("[dev-artifact-download] exact authenticated evidence download failed", file=sys.stderr)
        else:
            print(f"[dev-artifact-restore] ERROR: {error}", file=sys.stderr)
        return 75


if __name__ == "__main__":
    raise SystemExit(main())
