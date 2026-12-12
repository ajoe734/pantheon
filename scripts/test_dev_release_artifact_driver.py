"""Isolated driver contracts: synthetic Docker/HTTP, real files/Git/FDs.

No live VM, container creation, real credential, or deployment is used here.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import re
import shutil
import ssl
import stat
import sys
from types import SimpleNamespace
import uuid

import pytest

from scripts import dev_release_artifact_driver as d
from scripts.test_dev_release_artifacts import FakeDocker, IDS, STEADY_BFF, run_local_source_probe
from scripts import dev_release_artifacts as primitive


class Barrier:
    def __init__(self):
        self.calls = 0
        self.fail_at = None

    def check(self):
        self.calls += 1
        if self.fail_at is not None and self.calls >= self.fail_at:
            raise d.a.ArtifactError("fixture cancellation")


def split_services(fields):
    return {"services": {service: {"environment": {key: value for key, value in fields.items()
                                                   if key.startswith("PERSONA_EVALUATOR_") == (service != "operator-bff")}}
                         for service in d.CONFIG_SERVICES}}


class Docker(FakeDocker):
    def __init__(self, source):
        super().__init__()
        for image in self.images.values():
            image["revision"] = source
        self.owners = {service: {"container_id": f"{index + 100:064x}", "image_id": IDS[0],
                                 "started_at": "2026-09-09T00:00:00Z", "restart_count": 0}
                       for index, service in enumerate(d.OWNERS)}
        self.owner_status = {}
        self.recreate_seq = 0
        self.config = {**d.a.BASELINE_PRINCIPAL_CONFIG,
                       **dict.fromkeys(d.a.BASELINE_AUTH_FLAGS, "false")}
        self.baseline_config = None
        self.compose_fields = None
        self.render_drift = False
        self.config_drift = self.owner_drift = False
        self.extra_config = ""
        self.built = {}
        self.candidate_compose = None
        self.http = None
        self.build_contract_drift = None

    def call(self, *args, **kwargs):
        source = getattr(self, "source_row", None)
        if source and args[0] == "run":
            self.calls.append(args)
            return run_local_source_probe(self, args)
        if source and args[0] == "inspect" and args[-1] == source["container_id"]:
            if args[2] == d.a.STACK_FORMAT:
                self.calls.append(args)
                return json.dumps({"service": "source-ingest", "oneoff": "False", "image_id": source["image_id"],
                                   "status": "running", "exit_code": 0, "health_test": ["CMD", "true"], "health": "healthy"})
            if args[2] == d.a.SOURCE_PATH_FORMAT:
                return json.dumps("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH=" + str(self.source_journal)) + "\n"
            if args[2] == d.a.RESTART_FORMAT:
                return json.dumps("unless-stopped")
            if args[2] == d.a.ENV_FORMAT:
                return "[]"
        if args[0] == "ps" and len(args) == 5:
            self.calls.append(args)
            cids = [f"{index + 1:064x}" for index in range(len(d.a.SERVICES))]
            cids.extend(row["container_id"] for service in d.OWNERS if (row := self.owners.get(service)) is not None)
            if source:
                cids.append(source["container_id"])
            return "".join(cid + "\n" for cid in cids)
        if args[0] == "ps" and args[-1].rsplit("=", 1)[1] in d.OWNERS:
            self.calls.append(args)
            owner = self.owners[args[-1].rsplit("=", 1)[1]]
            return "" if owner is None else owner["container_id"]
        if args[0] == "ps" and args[-1].endswith("=persona-evaluator-agent"):
            self.calls.append(args)
            return "e" * 64
        if args[0] == "inspect" and args[2] == d.a.STACK_FORMAT and int(args[-1], 16) > len(d.a.SERVICES):
            self.calls.append(args)
            service, row = next((s, r) for s, r in self.owners.items() if r and r["container_id"] == args[-1])
            state = self.owner_status.get(service, {})
            return json.dumps({"service": service, "oneoff": "False", "image_id": row["image_id"],
                               "status": state.get("status", "running"), "exit_code": state.get("exit_code", 0),
                               "health_test": state.get("health_test", ["CMD", "true"]),
                               "health": state.get("health", "healthy")})
        if args[0] == "inspect" and args[2] == d.OWNER_FORMAT:
            self.calls.append(args)
            if int(args[-1], 16) <= 3:
                service = d.a.SERVICES[int(args[-1], 16) - 1]
                return json.dumps({"container_id": args[-1], "image_id": self.containers[service]["image_id"],
                                   "started_at": "2026-09-09T00:00:00Z", "restart_count": 0})
            return json.dumps(next(row for row in self.owners.values() if row and row["container_id"] == args[-1]))
        if args[0] == "start":
            self.calls.append(args)
            service, row = next((s, r) for s, r in self.owners.items() if r and r["container_id"] == args[1])
            self.recreate_seq += 1
            self.owner_status[service] = {"status": "running", "health": "healthy"}
            row["started_at"] = f"2026-09-09T00:02:{self.recreate_seq:02d}Z"
            return ""
        if args[0] == "inspect" and args[2] == d.CONFIG_FORMAT:
            self.calls.append(args)
            return "\n".join(json.dumps(key + "=" + value) for key, value in self.config.items()
                             if value is not None and key.startswith("PERSONA_EVALUATOR_") == (args[-1] == "e" * 64)) + self.extra_config + "\n"
        if args[:2] == ("image", "inspect") and args[3] == d.BUILT_IMAGE_FORMAT:
            self.calls.append(args)
            service = args[-1].removeprefix("pantheon-")
            row = self.built[service]
            result = json.dumps({key: row[key] for key in ("image_id", "oci_revision")})
            if row["git_sha"] is not None: result += "\n" + json.dumps("GIT_SHA=" + row["git_sha"])
            return result + "\n\n"  # Template newline plus Docker formatter newline.
        if args[0] == "compose" and "config" in args:
            self.calls.append(args)
            if "--images" in args:
                return "postgres:16-alpine\npantheon-" + args[-1] + "\n"
            compose_file = Path(args[args.index("-f") + 1])
            if "--env-file" in args:
                fields = {key: value for service in json.loads(compose_file.read_bytes())["services"].values()
                          for key, value in service["environment"].items()}
                for key, value in fields.items():
                    match = re.fullmatch(r"\$\{([A-Z_]+)(:-|-)(.*?)\}", value or "")
                    if match:
                        name, operator, default = match.groups()
                        fields[key] = os.environ.get(name, default)
                        if operator == ":-" and not fields[key]: fields[key] = default
                if self.render_drift:
                    fields["PANTHEON_BFF_MFA_REQUIRED"] = "true"
                return json.dumps(split_services(fields))
            fields = self.compose_fields
            self.declared_extra = getattr(self, "declared_extra", ())
            if fields is None:
                fields = {key: "${" + key + ":-" + (value or "") + "}"
                          for key, value in (self.baseline_config or self.config).items() if value is not None}
            if compose_file != self.candidate_compose:
                plain = split_services(fields)
                for name in (*self.owners, *self.containers, *self.declared_extra):
                    plain["services"].setdefault(name, {"environment": {}})
                return json.dumps(plain)
            split = split_services(fields)["services"]
            split.update({name: {"environment": {}} for name in (*self.owners, *self.containers, *self.declared_extra) if name not in split})
            model = {"services": {
                **split,
                **{service: {**split.get(service, {}), "build": {"context": str(self.candidate_compose.parent), "dockerfile": d.DOCKERFILES[service]}}
                   for service in d.a.SERVICES}
            }}
            if source:
                model["services"]["source-ingest"] = {
                    "build": {"context": str(self.candidate_compose.parent),
                              "dockerfile": "services/source_ingestion/Dockerfile"}}
            row = model["services"][d.a.SERVICES[0]]
            if self.build_contract_drift == "explicit_image": row["image"] = "pantheon-operator-bff"
            elif self.build_contract_drift == "dockerfile": row["build"]["dockerfile"] = "services/governance/Dockerfile"
            elif self.build_contract_drift == "context": row["build"]["context"] = "/unrelated/source"
            return json.dumps(model)
        try:
            result = super().call(*args, **kwargs)
        except primitive.ArtifactError as error:
            raise d.a.ArtifactError(str(error)) from None
        if args[0] == "compose":
            for service, row in (self.override or {}).get("services", {}).items():
                if service in self.owners:
                    self.recreate_seq += 1
                    self.owner_status[service] = {"status": "running", "health": "healthy"}
                    self.owners[service] = {
                        "container_id": f"{200 + self.recreate_seq:064x}",
                        "image_id": row["image"],
                        "started_at": f"2026-09-09T00:01:{self.recreate_seq:02d}Z",
                        "restart_count": 0,
                    }
            if self.http is not None:
                self.http.source = os.environ["GIT_SHA"]
                if self.http.recover_on_restore: self.http.version_failure = None
            for key in self.config:
                # An absent baseline key models an older Compose file without
                # this field. Existing keys use the driver's injected values.
                if self.baseline_config[key] is not None:
                    self.config[key] = os.environ.get(key, "")
                else:
                    self.config[key] = None
            if self.config_drift:
                self.config[next(iter(self.config))] = ""
            if self.owner_drift:
                self.owners["governance"]["restart_count"] += 1
        return result


class HTTP:
    def __init__(self, source, manifest):
        self.source, self.manifest = source, manifest
        self.calls = []
        self.fail = None
        self.version_failure = None
        self.recover_on_restore = False
        self.runtime_config = None
        # Absent by default: images that never reported the field must keep
        # proving the viewer round trip.
        self.dev_login_enabled = None
        self.login_mfa_verified = False
        self.login = {"access_token": "fixture-private-access-token", "meta": {"identity": "viewer"}, "scope": "viewer"}
        self.me = {"data": {"roles": ["viewer"], "operator_id": "pantheon-dev-viewer", "tenant_id": "tenant-dev",
                            "user": {"roles": ["viewer"], "operator_id": "pantheon-dev-viewer"}, "tenant": {"id": "tenant-dev"},
                            "environment": {"name": "dev", "auth_mode": "strict", "strict_auth": True},
                            "session": {"authenticated": True, "session_kind": "bearer", "fresh": True}}}

    def request(self, method, url, *, headers=None, body=None):
        self.calls.append((method, url, headers, body))
        path = d.urllib.parse.urlsplit(url).path
        if path == "/bff/version" and self.version_failure is not None:
            if isinstance(self.version_failure, Exception): raise self.version_failure
            return self.version_failure
        if path == self.fail:
            return 500, b'{"secret":"fixture-error-body"}'
        if path == "/health": return 200, b"{}"
        if path == "/bff/version":
            posture = {"auth_stub": False, "auth_mode": "strict"}
            if self.dev_login_enabled is not None:
                posture["dev_login_enabled"] = self.dev_login_enabled
            return 200, json.dumps({"source_commit_sha": self.source, "config_posture": posture}).encode()
        if path == "/deployment.json": return 200, self.manifest.read_bytes()
        if path == "/bff/auth/dev-login":
            # Model the legacy image's config-fed claim to make rollback auth
            # regression observable. This is not a real JWT or hosted proof.
            self.login_mfa_verified = self.runtime_config.get("PANTHEON_BFF_DEV_LOGIN_VIEWER_MFA_VERIFIED") == "true"
            return 200, json.dumps(self.login).encode()
        if path == "/bff/me":
            if self.runtime_config.get("PANTHEON_BFF_MFA_REQUIRED") == "true" and not self.login_mfa_verified:
                return 401, b"{}"
            return (200, json.dumps(self.me).encode()) if headers == {"Authorization": "Bearer fixture-private-access-token"} else (401, b"{}")
        raise AssertionError((method, url))


@pytest.fixture
def case(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    root.mkdir(mode=0o700)
    source = tmp_path / "baseline-source"
    source.mkdir()
    compose = source / "docker-compose.yml"
    compose.write_text("services: {}\n")
    codec = source / "services/source_ingestion/requirement_state.py"
    codec.parent.mkdir(parents=True)
    codec.write_bytes((Path(__file__).resolve().parents[1] / "services/source_ingestion/requirement_state.py").read_bytes())
    def git(*args):
        return subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    git("add", "docker-compose.yml", "services/source_ingestion/requirement_state.py")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "fixture baseline")
    source_sha = git("rev-parse", "HEAD")
    candidate_source = tmp_path / "candidate-source"
    git("worktree", "add", "--detach", str(candidate_source), source_sha)
    subprocess.run(["git", "-C", str(candidate_source), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "fixture candidate"], check=True, capture_output=True)
    candidate_sha = subprocess.run(["git", "-C", str(candidate_source), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    store = tmp_path / "releases"
    store.mkdir()
    release = store / "accepted-prior"
    release.mkdir()
    (release / "index.html").write_text("fixture exact FE")
    manifest = release / "deployment.json"
    manifest.write_text(json.dumps({"schemaVersion": 1, "repository": "ajoe734/execute-plans", "app": "execute-plans",
                                    "sourceBranch": "dev", "bffCommitEvidence": True, "deploymentState": "accepted",
                                    "frontendSha": "b" * 40, "bffCommit": source_sha,
                                    "artifactDigestSha256": d.a.frontend_dist_digest(release)}))
    link = tmp_path / "live"
    link.symlink_to(release)
    monkeypatch.setattr(d, "ROOT", root)
    monkeypatch.setattr(d, "FE_STORE", store)
    monkeypatch.setattr(d, "FE_LINK", link)
    monkeypatch.setattr(d.socket, "gethostname", lambda: d.VM)
    monkeypatch.setenv("PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID", str(uuid.uuid4()))
    monkeypatch.setenv("PANTHEON_BFF_DEV_LOGIN_VIEWER_CLIENT_ID", "fixture-viewer")
    monkeypatch.setenv("PANTHEON_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET", "fixture-private-viewer-secret")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "false")
    # Ensure mutations to these names made by the driver are reset per test.
    for key in (*d.BASELINE_CONFIG, "GIT_SHA", "PANTHEON_ENV", "COMPOSE_PROFILES"):
        monkeypatch.setenv(key, "fixture-ambient-value")
    args = SimpleNamespace(command="capture", artifact_root=root, environment="dev", project_id=d.PROJECT, vm=d.VM,
                           candidate_id="c" * 64, run_id="123456", attempt="2", controller_sha="d" * 40,
                           candidate_backend_sha=candidate_sha, candidate_frontend_sha="f" * 40,
                           previous_backend_sha=source_sha, previous_frontend_sha="b" * 40,
                           compose_file=compose, bff_url="http://127.0.0.1:8001", fe_url="http://127.0.0.1:8100",
                           fe_release_store=store, fe_live_link=link, manifest=None, manifest_sha256=None,
                           candidate_image_manifest=None, candidate_image_manifest_sha256=None)
    docker, http = Docker(source_sha), HTTP(source_sha, manifest)
    docker.http = http
    http.runtime_config = docker.config
    docker.candidate_compose = candidate_source / "docker-compose.yml"
    docker.built = {service: {"image_id": "sha256:" + str(index) * 64, "oci_revision": candidate_sha,
                             "git_sha": candidate_sha if service != "loop-run-projector-scheduler" else None,
                             "compose_image": "pantheon-" + service} for index, service in enumerate(d.a.SERVICES, 4)}
    docker.images.update({row["image_id"]: {"id": row["image_id"], "revision": candidate_sha, "repo_digests": None} for row in docker.built.values()})
    return SimpleNamespace(args=args, docker=docker, http=http, barrier=Barrier(), release=release, git=git, baseline_compose=compose)


def execute(case, operation=None):
    if operation: case.args.command = operation
    return d.run(case.args, docker=case.docker, http=case.http, barrier=case.barrier)


def seal(case, *, admit_candidate=True):
    result = execute(case)
    case.docker.baseline_config = dict(result["manifest"]["baseline_nonsecret_config"])
    case.args.manifest = Path(result["manifest_path"])
    case.args.manifest_sha256 = result["manifest_sha256"]
    if admit_candidate:
        admit(case)
    case.docker.calls.clear()
    return result


def admit(case):
    previous = case.args.compose_file
    case.args.compose_file = case.docker.candidate_compose
    try:
        result = execute(case, "seal-candidate")
    finally:
        case.args.compose_file = previous
        case.args.command = "capture"
    case.args.candidate_image_manifest = Path(result["candidate_image_manifest_path"])
    case.args.candidate_image_manifest_sha256 = result["candidate_image_manifest_sha256"]
    return result


def no_replacement(case):
    assert not any((call[0] == "compose" and "up" in call) or call[:2] == ("image", "load") for call in case.docker.calls)


@pytest.mark.parametrize("hostname", [d.VM, f"{d.VM}.c.{d.PROJECT}.internal"])
def test_identity_accepts_exact_gce_short_or_qualified_hostname(case, monkeypatch, hostname):
    monkeypatch.setattr(d.socket, "gethostname", lambda: hostname)
    identity, lease_id = d._identity(case.args)
    assert identity["candidate_backend_sha"] == case.args.candidate_backend_sha
    assert lease_id == os.environ["PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID"]
    assert not case.docker.calls


@pytest.mark.parametrize("hostname", [
    "production", f"{d.VM}.c.other-project.internal",
    f"other-vm.c.{d.PROJECT}.internal", f"{d.VM}.attacker.example",
])
def test_identity_rejects_other_hosts_and_projects(case, monkeypatch, hostname):
    monkeypatch.setattr(d.socket, "gethostname", lambda: hostname)
    with pytest.raises(d.a.ArtifactError, match="approved dev VM"):
        d._identity(case.args)
    assert not case.docker.calls


def test_candidate_producer_seals_built_images_before_rollout(case):
    baseline = seal(case, admit_candidate=False)
    receipt = admit(case)
    assert set(receipt) == {"candidate_image_manifest_path", "candidate_image_manifest_sha256", "candidate_image_manifest",
                            "candidate_image_override_path", "candidate_image_override_sha256"}
    record = receipt["candidate_image_manifest"]
    assert record["baseline_manifest_sha256"] == baseline["manifest_sha256"]
    assert record["identity"]["candidate_backend_sha"] == case.args.candidate_backend_sha
    assert record["candidate_compose_sha256"] == hashlib.sha256(case.docker.candidate_compose.read_bytes()).hexdigest()
    assert record["services"] == case.docker.built
    path = Path(receipt["candidate_image_manifest_path"])
    assert path.name == "candidate-images.json" and path.parent == case.args.manifest.parent
    assert hashlib.sha256(path.read_bytes()).hexdigest() == receipt["candidate_image_manifest_sha256"]
    override = Path(receipt["candidate_image_override_path"])
    assert override.name == "candidate-images.override.json"
    assert hashlib.sha256(override.read_bytes()).hexdigest() == receipt["candidate_image_override_sha256"]
    expected_override = {"services": {service: {"image": row["image_id"], "pull_policy": "never"}
                                      for service, row in case.docker.built.items()}}
    expected_override["services"]["operator-bff"]["environment"] = {
        "BFF_IMAGE_DIGEST": case.docker.built["operator-bff"]["image_id"]}
    assert json.loads(override.read_bytes()) == expected_override
    assert "fixture-private" not in json.dumps(receipt)
    no_replacement(case)
    assert all(row["image_id"] == IDS[index] for index, row in enumerate(case.docker.containers.values()))


@pytest.mark.parametrize("change", ["explicit_image", "dockerfile", "context", "revision", "missing_bff_git", "conflicting_git", "already_replaced"])
def test_candidate_producer_fails_before_admitting_unqualified_images(case, change):
    seal(case, admit_candidate=False)
    if change in ("explicit_image", "dockerfile", "context"): case.docker.build_contract_drift = change
    elif change == "revision": case.docker.built[d.a.SERVICES[0]]["oci_revision"] = "0" * 40
    elif change == "missing_bff_git": case.docker.built[d.a.SERVICES[0]]["git_sha"] = None
    elif change == "conflicting_git": case.docker.built[d.a.SERVICES[0]]["git_sha"] = "0" * 40
    elif change == "already_replaced": case.docker.containers[d.a.SERVICES[1]]["image_id"] = case.docker.built[d.a.SERVICES[1]]["image_id"]
    with pytest.raises(d.a.ArtifactError): admit(case)
    assert not (case.args.manifest.parent / "candidate-images.json").exists()
    no_replacement(case)


def test_candidate_producer_cannot_rewrite_prior_admission(case):
    seal(case)
    before = case.args.candidate_image_manifest.read_bytes()
    with pytest.raises(d.a.ArtifactError, match="already sealed"): admit(case)
    assert case.args.candidate_image_manifest.read_bytes() == before


@pytest.mark.parametrize("change", ["missing_path", "missing_hash", "hash", "path", "baseline", "identity", "service", "source", "override", "bytes", "extra"])
def test_restore_requires_earlier_external_candidate_receipt_not_current_discovery(case, change):
    seal(case)
    path = case.args.candidate_image_manifest
    if change == "missing_path": case.args.candidate_image_manifest = None
    elif change == "missing_hash": case.args.candidate_image_manifest_sha256 = None
    elif change == "hash": case.args.candidate_image_manifest_sha256 = "0" * 64
    elif change == "path": case.args.candidate_image_manifest = path.with_name("other-candidate.json")
    elif change == "bytes": path.write_bytes(path.read_bytes() + b" ")
    elif change == "override": path.with_name("candidate-images.override.json").write_text('{"services":{}}')
    else:
        value = json.loads(path.read_bytes())
        if change == "baseline": value["baseline_manifest_sha256"] = "0" * 64
        elif change == "identity": value["identity"]["attempt"] = "99"
        elif change == "service": value["services"]["governance"] = value["services"][d.a.SERVICES[0]]
        elif change == "source": value["services"][d.a.SERVICES[0]]["oci_revision"] = "0" * 40
        elif change == "extra": value["arbitrary_observed_images"] = {}
        raw = d.a.manifest_bytes(value); path.write_bytes(raw)
        case.args.candidate_image_manifest_sha256 = hashlib.sha256(raw).hexdigest()
    with pytest.raises(d.a.ArtifactError): execute(case, "restore")
    no_replacement(case)


@pytest.mark.parametrize("service", d.a.SERVICES)
def test_same_source_unadmitted_current_image_never_gets_overwritten(case, service):
    seal(case)
    case.docker.containers[service]["image_id"] = "sha256:" + "9" * 64
    # Public source still equals the admitted prior source: insufficient proof.
    assert case.http.source == case.args.previous_backend_sha
    with pytest.raises(d.a.ArtifactError, match="neither admitted"): execute(case, "restore")
    no_replacement(case)


def test_partial_candidate_rollout_is_recoverable_only_with_bound_receipt(case):
    seal(case)
    case.docker.containers[d.a.SERVICES[1]]["image_id"] = case.docker.built[d.a.SERVICES[1]]["image_id"]
    result = execute(case, "restore")
    assert result["images"] == dict(zip(d.a.SERVICES, IDS))


@pytest.mark.parametrize("failure", ["wrong_source", "unavailable_source"])
def test_current_source_must_match_the_admitted_current_bff_image(case, failure):
    seal(case)
    if failure == "wrong_source": case.http.source = case.args.candidate_backend_sha  # BFF image is still prior.
    else: case.http.fail = "/bff/version"
    with pytest.raises(d.a.ArtifactError, match="current public BFF source"): execute(case, "restore")
    no_replacement(case)


@pytest.mark.parametrize("failure,observation", [
    ((502, b"bad gateway"), "unavailable_http_502"),
    ((503, b"service unavailable"), "unavailable_http_503"),
    ((504, b"gateway timeout"), "unavailable_http_504"),
    (d.urllib.error.URLError(ConnectionRefusedError("fixture-private-refusal")), "unavailable_connection_refused"),
    (ConnectionResetError("fixture-private-reset"), "unavailable_connection_reset"),
    (TimeoutError("fixture-private-timeout"), "unavailable_timeout"),
])
def test_exact_failed_candidate_can_restore_when_public_http_is_unavailable(case, failure, observation):
    seal(case)
    for service in d.a.SERVICES:
        case.docker.containers[service]["image_id"] = case.docker.built[service]["image_id"]
    case.http.version_failure = failure
    case.http.recover_on_restore = True
    result = execute(case, "restore")
    assert result["images"] == dict(zip(d.a.SERVICES, IDS))
    assert result["pre_restore_source_observations"] == [observation]
    assert result["public"]["source_sha"] == case.args.previous_backend_sha
    assert result["public"]["authenticated_viewer_readback_verified"] is True
    assert "fixture-private" not in json.dumps(result)


@pytest.mark.parametrize("failure", [
    (200, b"invalid JSON"), (200, b'{}'), (401, b"unauthorized"), (500, b"internal server error"),
    d.urllib.error.URLError(ssl.SSLCertVerificationError("fixture-untrusted-certificate")),
    d.urllib.error.URLError("untyped opaque network failure"),
])
def test_candidate_receipt_does_not_bypass_known_identity_or_tls_failures(case, failure):
    seal(case)
    for service in d.a.SERVICES:
        case.docker.containers[service]["image_id"] = case.docker.built[service]["image_id"]
    case.http.version_failure = failure
    with pytest.raises(d.a.ArtifactError): execute(case, "restore")
    no_replacement(case)


def test_unavailable_public_api_never_blesses_an_unadmitted_image(case):
    seal(case)
    case.docker.containers[d.a.SERVICES[0]]["image_id"] = "sha256:" + "9" * 64
    case.http.version_failure = (502, b"bad gateway")
    with pytest.raises(d.a.ArtifactError, match="neither admitted"): execute(case, "restore")
    no_replacement(case)


def test_postrestore_public_failure_still_prevents_success(case):
    seal(case)
    case.http.version_failure = (502, b"still unavailable")
    with pytest.raises(d.a.ArtifactError): execute(case, "restore")
    assert any(call[0] == "compose" and "up" in call for call in case.docker.calls)


def test_cas_rechecks_live_images_after_archive_load_before_container_replacement(case):
    seal(case)
    case.docker.images.clear()
    original = case.docker.call
    def drift(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[:2] == ("image", "load"):
            case.docker.containers[d.a.SERVICES[0]]["image_id"] = "sha256:" + "9" * 64
        return result
    case.docker.call = drift
    with pytest.raises(d.a.ArtifactError, match="changed before"): execute(case, "restore")
    assert not any(call[0] == "compose" and "up" in call for call in case.docker.calls)


def test_capture_verify_and_sanitized_external_seal(case):
    captured = seal(case)
    manifest = captured["manifest"]
    assert manifest["identity"]["controller_sha"] == case.args.controller_sha
    assert manifest["identity"]["previous_backend_sha"] == case.args.previous_backend_sha
    assert manifest["baseline_nonsecret_config"] == case.docker.config
    assert set(manifest["baseline_nonsecret_config"]) == set(d.BASELINE_CONFIG)
    assert case.args.manifest.stat().st_mode & 0o777 == 0o600
    assert case.args.manifest_sha256 == hashlib.sha256(case.args.manifest.read_bytes()).hexdigest()
    assert (case.args.manifest.parent / "baseline-compose.yml").read_bytes() == case.args.compose_file.read_bytes()
    result = execute(case, "verify")
    assert result["protected_owners_unchanged"] and result["baseline_nonsecret_config_verified"]
    assert result["public"]["strict_auth_denials_verified"]
    assert result["public"]["authenticated_viewer_readback_verified"]
    assert "fixture-private" not in json.dumps((captured, result))
    assert "Config.Env" not in d.OWNER_FORMAT
    assert "{{json .Config.Env}}" not in str(case.docker.calls)
    no_replacement(case)


@pytest.mark.parametrize("health", ["unhealthy", "starting", None])
def test_degraded_predecessor_can_be_captured_and_candidate_admitted(case, health):
    service = "loop-run-projector-scheduler"
    case.docker.containers[service]["health"] = health
    captured = seal(case)
    assert captured["manifest"]["image_bundle"]["services"][service]["image_id"] == IDS[2]
    assert case.args.candidate_image_manifest.is_file()
    no_replacement(case)
    # Saving the exact predecessor is not a successful health verification.
    with pytest.raises(d.a.ArtifactError, match="not running and healthy"):
        execute(case, "verify")


def test_same_source_different_images_requires_exact_restore(case):
    captured = seal(case)
    for row in case.docker.containers.values(): row["image_id"] = "sha256:" + "9" * 64
    with pytest.raises(d.a.ArtifactError, match="image readback differs"):
        execute(case, "verify")
    no_replacement(case)
    with pytest.raises(d.a.ArtifactError, match="neither admitted"):
        execute(case, "restore")
    no_replacement(case)
    for service, row in case.docker.containers.items(): row["image_id"] = case.docker.built[service]["image_id"]
    case.http.source = case.args.candidate_backend_sha
    case.docker.images.clear()
    result = execute(case, "restore")
    assert result["images"] == dict(zip(d.a.SERVICES, IDS))
    command = next(call for call in case.docker.calls if call[0] == "compose" and "up" in call)
    assert command[-3:] == d.a.SERVICES
    assert "--no-build" in command and "--no-deps" in command
    assert command[command.index("--pull") + 1] == "never"
    assert "--build" not in command and "build" not in command
    assert case.docker.config == captured["manifest"]["baseline_nonsecret_config"]
    assert os.environ["COMPOSE_PROFILES"] == ""


@pytest.mark.parametrize("field", [*d.IDENTITY_FIELDS, "environment", "project_id", "vm", "artifact_root", "fe_live_link", "fe_release_store"])
def test_scope_mismatch_fails_before_mutation(case, field):
    seal(case)
    old = getattr(case.args, field)
    setattr(case.args, field, old / "different" if isinstance(old, Path) else ("0" if field in ("run_id", "attempt") else "0" * len(old)))
    with pytest.raises(d.a.ArtifactError): execute(case, "restore")
    no_replacement(case)


@pytest.mark.parametrize("failure", ["hash", "extra_field", "fe_source", "archive", "compose", "manifest_path", "symlink", "lease", "host", "strict_auth"])
def test_preconditions_reject_before_container_replacement(case, monkeypatch, failure):
    captured = seal(case)
    if failure == "hash": case.args.manifest_sha256 = "0" * 64
    elif failure in ("extra_field", "fe_source"):
        outer = captured["manifest"]
        if failure == "extra_field": outer["secret"] = "never accepted"
        else: outer["frontend"]["frontend_sha"] = "0" * 40
        raw = d.a.manifest_bytes(outer)
        case.args.manifest.write_bytes(raw)
        case.args.manifest_sha256 = hashlib.sha256(raw).hexdigest()
    elif failure == "archive": next((d.ROOT / "images").glob("*.tar")).write_bytes(b"tampered")
    elif failure == "compose": case.args.compose_file.write_bytes(b"services: {governance: {}}\n")
    elif failure == "manifest_path": case.args.manifest = case.args.manifest.parent / "elsewhere.json"
    elif failure == "symlink":
        original = case.args.manifest
        target = original.with_name("other.json")
        original.rename(target); original.symlink_to(target)
    elif failure == "lease": monkeypatch.delenv("PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID")
    elif failure == "host": monkeypatch.setattr(d.socket, "gethostname", lambda: "production")
    elif failure == "strict_auth": monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    with pytest.raises(d.a.ArtifactError): execute(case, "restore")
    no_replacement(case)


@pytest.mark.parametrize("failure", ["assets", "manifest_bytes", "target"])
def test_fe_owned_restoration_is_precondition_even_when_sources_equal(case, failure):
    seal(case)
    if failure == "assets": (case.release / "index.html").write_text("changed bytes")
    elif failure == "manifest_bytes":
        path = case.release / "deployment.json"
        path.write_bytes(path.read_bytes() + b"\n")
    elif failure == "target":
        import shutil
        alternate = case.release.with_name("same-source-other-target")
        shutil.copytree(case.release, alternate)
        case.args.fe_live_link.unlink(); case.args.fe_live_link.symlink_to(alternate)
    with pytest.raises(d.a.ArtifactError): execute(case, "restore")
    no_replacement(case)


@pytest.mark.parametrize("value", [None, ""])
def test_absent_or_empty_baseline_file_binding_never_creates_authority(case, value):
    key = "PANTHEON_PERSONA_GOVERNANCE_SERVICE_TOKEN_FILE"
    case.docker.config[key] = value
    seal(case)
    result = execute(case, "restore")
    assert result["baseline_nonsecret_config_verified"]
    assert case.docker.config[key] == value
    assert os.environ[key] == ""


def test_restore_old_auth_flags_from_seal_not_password_only_candidate_defaults(case, monkeypatch):
    for key in d.a.BASELINE_AUTH_FLAGS:
        case.docker.config[key] = "true"
    captured = seal(case)
    # The admitted candidate uses password-only login. Its environment must not
    # replace the old image's true/true settings on exact-artifact rollback.
    for service in d.a.SERVICES:
        case.docker.containers[service]["image_id"] = case.docker.built[service]["image_id"]
    case.http.source = case.args.candidate_backend_sha
    for key in d.a.BASELINE_AUTH_FLAGS:
        case.docker.config[key] = "false" if key.endswith("MFA_REQUIRED") else None
        monkeypatch.setenv(key, "false")
    result = execute(case, "restore")
    assert case.docker.config == captured["manifest"]["baseline_nonsecret_config"]
    assert all(os.environ[key] == "true" for key in d.a.BASELINE_AUTH_FLAGS)
    assert case.http.login_mfa_verified is True
    assert result["public"]["authenticated_viewer_readback_verified"] is True
    assert execute(case, "verify")["baseline_nonsecret_config_verified"] is True


@pytest.mark.parametrize("value", [None, "", "false", "False", "0", "no", "off"])
def test_representable_literal_baseline_does_not_inherit_ambient_static_mfa(case, monkeypatch, value):
    for key in d.a.BASELINE_AUTH_FLAGS:
        case.docker.config[key] = value
    captured = seal(case)
    for key in d.a.BASELINE_AUTH_FLAGS:
        monkeypatch.setenv(key, "true")
    result = execute(case, "restore")
    assert case.docker.config == captured["manifest"]["baseline_nonsecret_config"]
    assert all(os.environ[key] == (value or "") for key in d.a.BASELINE_AUTH_FLAGS)
    assert case.http.login_mfa_verified is False
    assert result["public"]["authenticated_viewer_readback_verified"] is True


@pytest.mark.parametrize("operation", ["capture", "seal-candidate", "restore"])
def test_unrepresentable_baseline_refuses_before_seal_or_replacement(case, operation):
    if operation != "capture":
        seal(case, admit_candidate=operation == "restore")
    case.docker.render_drift = True
    with pytest.raises(d.a.ArtifactError, match="cannot be represented"):
        if operation == "seal-candidate":
            admit(case)
        else:
            execute(case, operation)
    no_replacement(case)
    if operation == "capture":
        assert not list(d.ROOT.rglob("manifest.json"))
    elif operation == "seal-candidate":
        assert not (case.args.manifest.parent / "candidate-images.json").exists()
    assert not list(d.ROOT.glob(".config-render-*"))


@pytest.mark.parametrize("legacy_fields", [True, False], ids=["old-compose", "new-compose"])
@pytest.mark.parametrize("value", [None, "", "true", "false", "False", "0", "no", "off"])
def test_real_compose_auth_defaults_require_representable_baseline(case, monkeypatch, legacy_fields, value):
    if shutil.which("docker") is None:
        pytest.skip("requires Docker Compose renderer, never a Docker daemon")
    check = subprocess.run(["docker", "compose", "version"], capture_output=True)
    if check.returncode:
        pytest.skip("requires Docker Compose renderer, never a Docker daemon")
    # These are the actual old/new field expressions, rendered by Compose, not
    # an emulation of its ${VAR:-false} semantics. No credentials are supplied.
    fields = {key: "${" + key + ":-" + expected + "}" for key, expected in d.a.BASELINE_PRINCIPAL_CONFIG.items()}
    fields["PANTHEON_BFF_MFA_REQUIRED"] = "${PANTHEON_BFF_MFA_REQUIRED:-false}"
    if legacy_fields:
        fields.update({key: "${" + key + ":-false}" for key in d.a.BASELINE_AUTH_FLAGS[1:]})
    compose = case.args.compose_file.parent / "auth-only-compose.json"
    compose.write_text(json.dumps({"services": {service: {"image": "fixture-never-run", "environment": block["services"][service]["environment"]}
                                                for block in [split_services(fields)] for service in d.CONFIG_SERVICES}}))
    expected = {**d.a.BASELINE_PRINCIPAL_CONFIG, **dict.fromkeys(d.a.BASELINE_AUTH_FLAGS, value)}
    if not legacy_fields:
        expected.update(dict.fromkeys(d.a.BASELINE_AUTH_FLAGS[1:], None))
    class RenderOnly:
        def call(self, *args, **kwargs):
            assert args[0] == "compose" and "config" in args
            environment = {"PATH": os.environ["PATH"], **{key: os.environ[key] for key in d.BASELINE_CONFIG if key in os.environ}}
            result = subprocess.run(["docker", *args], env=environment, capture_output=True, text=True, timeout=20)
            if result.returncode:
                raise d.a.ArtifactError("isolated Compose renderer failed")
            return result.stdout
    before = {key: os.environ.get(key) for key in d.BASELINE_CONFIG}
    if value in (None, ""):
        with pytest.raises(d.a.ArtifactError, match="cannot be represented"):
            d._check_compose_config(compose, expected, RenderOnly())
    else:
        d._check_compose_config(compose, expected, RenderOnly())
    assert {key: os.environ.get(key) for key in d.BASELINE_CONFIG} == before
    assert not list(d.ROOT.glob(".config-render-*"))


@pytest.mark.parametrize("value", [None, ""])
def test_real_compose_literal_empty_or_omitted_auth_fields_can_be_represented(case, value):
    if shutil.which("docker") is None:
        pytest.skip("requires Docker Compose renderer, never a Docker daemon")
    expected = {**d.a.BASELINE_PRINCIPAL_CONFIG, **dict.fromkeys(d.a.BASELINE_AUTH_FLAGS, value)}
    fields = {key: setting for key, setting in expected.items() if setting is not None}
    compose = case.args.compose_file.parent / "literal-auth-compose.json"
    compose.write_text(json.dumps({"services": {service: {"image": "fixture-never-run", "environment": block["services"][service]["environment"]}
                                                for block in [split_services(fields)] for service in d.CONFIG_SERVICES}}))
    class RenderOnly:
        def call(self, *args, **kwargs):
            assert args[0] == "compose" and "config" in args
            result = subprocess.run(["docker", *args], env={"PATH": os.environ["PATH"]}, capture_output=True, text=True, timeout=20)
            if result.returncode:
                raise d.a.ArtifactError("isolated Compose renderer failed")
            return result.stdout
    d._check_compose_config(compose, expected, RenderOnly())


@pytest.mark.parametrize("key", d.a.BASELINE_AUTH_FLAGS)
@pytest.mark.parametrize("failure", ["missing", "invalid", "tampered"])
def test_unknown_or_tampered_auth_baseline_rejects_before_restore_mutation(case, key, failure):
    seal(case)
    manifest = json.loads(case.args.manifest.read_bytes())
    config = manifest["baseline_nonsecret_config"]
    if failure == "missing":
        del config[key]
    else:
        config[key] = "fixture-private-not-a-boolean" if failure == "invalid" else "true"
    raw = d.a.manifest_bytes(manifest)
    case.args.manifest.write_bytes(raw)
    if failure != "tampered":
        case.args.manifest_sha256 = hashlib.sha256(raw).hexdigest()
    with pytest.raises(d.a.ArtifactError) as error:
        execute(case, "restore")
    assert "fixture-private" not in str(error.value)
    no_replacement(case)


@pytest.mark.parametrize("key", d.a.BASELINE_AUTH_FLAGS)
@pytest.mark.parametrize("value", [True, False, 1, "fixture-private-secret", "true\n", "true=false"])
def test_auth_manifest_validator_rejects_nonboolean_data(key, value):
    # Exercise validation directly for nonstrings: Docker Config.Env values are
    # strings, while a malformed incoming manifest may contain JSON booleans.
    config = {**d.a.BASELINE_PRINCIPAL_CONFIG, **dict.fromkeys(d.a.BASELINE_AUTH_FLAGS, None), key: value}
    with pytest.raises(d.a.ArtifactError) as error:
        d._validate_config(config)
    assert "fixture-private" not in str(error.value)


@pytest.mark.parametrize("failure", ["path", "evaluator", "actor", "auth", "unexpected", "duplicate"])
def test_nonsecret_configuration_allowlist_fails_before_sealing(case, failure):
    if failure == "path": case.docker.config["PANTHEON_PERSONA_GOVERNANCE_SERVICE_TOKEN_FILE"] = "/unapproved/token"
    elif failure == "evaluator": case.docker.config["PERSONA_EVALUATOR_GOVERNANCE_TOKEN_FILE"] = "/unapproved/token"
    elif failure == "actor": case.docker.config["PANTHEON_PERSONA_GOVERNANCE_ACTOR_ID"] = "operator-admin"
    elif failure == "auth": case.docker.config["PANTHEON_BFF_MFA_REQUIRED"] = "fixture-private-not-a-boolean"
    elif failure == "unexpected": case.docker.extra_config = '\n"UNEXPECTED_SECRET=never-print"'
    else: case.docker.extra_config = '\n"PANTHEON_PERSONA_GOVERNANCE_ACTOR_ID="'
    with pytest.raises(d.a.ArtifactError): execute(case)
    assert not list(d.ROOT.rglob("manifest.json"))
    no_replacement(case)


@pytest.mark.parametrize("failure", ["owner", "config", "public", "image"])
def test_failed_post_restore_readback_never_reports_success(case, failure):
    seal(case)
    if failure == "owner": case.docker.owner_drift = True
    elif failure == "config": case.docker.config_drift = True
    elif failure == "public": case.http.source = "0" * 40
    elif failure == "image": case.docker.drift = True
    with pytest.raises(d.a.ArtifactError): execute(case, "restore")


@pytest.mark.parametrize("change", ["login_role", "role", "user_role", "subject", "tenant", "tenant_object", "environment", "strict", "session", "missing"])
def test_http_200_is_not_enough_for_server_bound_viewer_readback(case, change):
    data = case.http.me["data"]
    if change == "login_role": case.http.login["meta"]["identity"] = "operator_a"
    elif change == "role": data["roles"] = ["viewer", "operator"]
    elif change == "user_role": data["user"]["roles"] = ["admin"]
    elif change == "subject": data["operator_id"] = "other-viewer"
    elif change == "tenant": data["tenant_id"] = "default"
    elif change == "tenant_object": data["tenant"]["id"] = "production"
    elif change == "environment": data["environment"]["name"] = "production"
    elif change == "strict": data["environment"]["strict_auth"] = False
    elif change == "session": data["session"]["session_kind"] = "stub"
    elif change == "missing": data.pop("user")
    with pytest.raises(d.a.ArtifactError): execute(case)
    assert not list(d.ROOT.rglob("manifest.json"))
    no_replacement(case)


def test_missing_optional_issuer_is_recorded_without_starting_it(case):
    case.docker.owners["dev-paper-principal-issuer"] = None
    seal(case)
    assert execute(case, "restore")["owners"]["dev-paper-principal-issuer"] is None


def test_baseline_compose_requires_actual_old_git_head_and_blob(case):
    path = case.args.compose_file
    assert d._compose_bytes(path, case.args.previous_backend_sha) == path.read_bytes()
    # Unrelated runtime state is permitted, but a HEAD mismatch is not.
    (path.parent / "runtime.fixture").write_text("unrelated live state")
    assert d._compose_bytes(path, case.args.previous_backend_sha) == path.read_bytes()
    case.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "other source")
    with pytest.raises(d.a.ArtifactError, match="baseline source blob"):
        d._compose_bytes(path, case.args.previous_backend_sha)


def test_sealed_capture_cannot_be_silently_recaptured(case):
    result = seal(case)
    before = case.args.manifest.read_bytes()
    with pytest.raises(d.a.ArtifactError, match="already sealed"): execute(case, "capture")
    assert case.args.manifest.read_bytes() == before
    assert hashlib.sha256(before).hexdigest() == result["manifest_sha256"]


def test_atomic_publish_is_private_immutable_and_rejects_symlink(tmp_path):
    tmp_path.chmod(0o700)
    target = tmp_path / "manifest.json"
    d._publish(target, b"exact bytes")
    d._publish(target, b"exact bytes")
    with pytest.raises(d.a.ArtifactError): d._publish(target, b"different")
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(d.a.ArtifactError): d._publish(link, b"exact bytes")
    assert target.read_bytes() == b"exact bytes"
    assert target.stat().st_mode & 0o777 == 0o600
    assert not list(tmp_path.glob(".seal-*"))


@pytest.mark.parametrize("url", ["http://production.invalid", "http://35.201.204.12", "http://localhost@production.invalid", "http://localhost/?token=secret", "http://api.dev.mvl-cap.tw", "file:///etc/passwd"])
def test_endpoint_boundary(url):
    with pytest.raises(d.a.ArtifactError): d._url(url, "bff")


def test_private_channel_requires_pulses_and_rejects_eof_and_staleness(monkeypatch):
    read_fd, write_fd = os.pipe()
    try:
        barrier = d.CancellationBarrier(read_fd, max_silence=1)
        os.write(write_fd, b"p")
        barrier.check()
        original = d.time.monotonic
        monkeypatch.setattr(d.time, "monotonic", lambda: original() + 2)
        with pytest.raises(d.a.ArtifactError, match="stale"): barrier.check()
        monkeypatch.setattr(d.time, "monotonic", original)
        os.close(write_fd); write_fd = None
        with pytest.raises(d.a.ArtifactError, match="closed"): barrier.check()
    finally:
        os.close(read_fd)
        if write_fd is not None: os.close(write_fd)


def test_queued_pulse_followed_by_eof_is_not_a_valid_heartbeat():
    read_fd, write_fd = os.pipe()
    try:
        barrier = d.CancellationBarrier(read_fd)
        os.write(write_fd, b"previously-queued-pulse")
        os.close(write_fd)
        with pytest.raises(d.a.ArtifactError, match="closed"): barrier.check()
    finally:
        os.close(read_fd)


def test_uuid_context_and_live_parent_do_not_replace_first_channel_pulse(monkeypatch):
    read_fd, write_fd = os.pipe()
    try:
        barrier = d.CancellationBarrier(read_fd, max_silence=1)
        original = d.time.monotonic
        monkeypatch.setattr(d.time, "monotonic", lambda: original() + 2)
        with pytest.raises(d.a.ArtifactError, match="never became ready"): barrier.check()
    finally:
        os.close(read_fd); os.close(write_fd)


def test_private_channel_rejects_parent_replacement(monkeypatch):
    read_fd, write_fd = os.pipe()
    try:
        barrier = d.CancellationBarrier(read_fd)
        os.write(write_fd, b"p")
        monkeypatch.setattr(d, "_parent_identity", lambda _pid: "reused-pid-new-starttime")
        with pytest.raises(d.a.ArtifactError, match="parent changed"): barrier.check()
    finally:
        os.close(read_fd); os.close(write_fd)


def test_private_channel_rejects_regular_file_and_stdio(tmp_path):
    with (tmp_path / "not-channel").open("wb") as stream:
        with pytest.raises(d.a.ArtifactError): d.CancellationBarrier(stream.fileno())
    with pytest.raises(d.a.ArtifactError): d.CancellationBarrier(0)


def test_guarded_child_is_cancelled_and_only_local_docker_host_used(tmp_path, monkeypatch):
    executable = tmp_path / "fake-docker"
    marker = tmp_path / "child.json"
    executable.write_text(f"#!{sys.executable}\nimport json,os,sys,time\nfrom pathlib import Path\nPath({str(marker)!r}).write_text(json.dumps({{'pid':os.getpid(),'pgid':os.getpgrp(),'args':sys.argv[1:],'remote':os.environ.get('DOCKER_HOST')}}))\ntime.sleep(30)\n")
    executable.chmod(0o700)
    monkeypatch.setenv("DOCKER_HOST", "tcp://unapproved.invalid:2375")
    barrier = Barrier()
    barrier.fail_at = 5
    with pytest.raises(d.a.ArtifactError, match="cancellation"):
        d.GuardedDocker(barrier, executable=str(executable)).call("image", "inspect", IDS[0])
    row = json.loads(marker.read_text())
    assert row["args"][:2] == ["--host", "unix:///var/run/docker.sock"]
    assert row["pgid"] == os.getpgrp(), "Docker CLI must remain in the watchdog-controlled process group"
    assert row["remote"] is None
    with pytest.raises(ProcessLookupError): os.kill(row["pid"], 0)


def test_cli_errors_are_sanitized_and_never_claim_completion(monkeypatch, capsys):
    def failure(_argv): raise RuntimeError("fixture-private-token subprocess-secret-error")
    monkeypatch.setattr(d, "parse_args", failure)
    assert d.main([]) == 75
    output = capsys.readouterr()
    assert output.out == ""
    record = json.loads(output.err)
    assert record["status"] == "error"
    assert record["error_code"] == d.a.FAILURE_CODE
    assert record["failure_stage"] == "initialize"
    assert record["failure_kind"] == "unexpected"
    assert record["failure_location"].startswith("dev_release_artifact_driver.py:")
    assert "fixture-private" not in output.err and "subprocess-secret" not in output.err


@pytest.mark.parametrize("failure,kind", [("public-health", "contract"), ("json-body", "invalid-data")])
def test_main_reports_actual_capture_failure_location_without_namespace_stage(case, monkeypatch, capsys, failure, kind):
    case.args.guard_channel_fd = 9
    case.args.guard_max_silence_seconds = 10
    monkeypatch.setattr(d, "parse_args", lambda _argv: case.args)
    monkeypatch.setattr(d, "CancellationBarrier", lambda *_args, **_kwargs: case.barrier)
    monkeypatch.setattr(d, "GuardedDocker", lambda _barrier: case.docker)
    monkeypatch.setattr(d, "HTTP", lambda: case.http)
    if failure == "public-health":
        case.http.fail = "/health"
    else:
        case.http.version_failure = (200, b"invalid fixture-private-body")
    assert d.main([]) == 75
    output = capsys.readouterr()
    row = json.loads(output.err)
    assert row["failure_stage"] == "capture" and row["failure_kind"] == kind
    expected_source = "dev_release_artifact_driver.py:" if failure == "public-health" else "dev_release_artifacts.py:"
    assert row["failure_location"].startswith(expected_source)
    assert not hasattr(case.args, "_diagnostic_stage")
    assert "fixture-private" not in output.err and "fixture-error-body" not in output.err
    assert output.out == "" and not list(d.ROOT.rglob("manifest.json"))
    no_replacement(case)


def test_cancellation_before_capture_never_seals(case):
    case.barrier.fail_at = 1
    with pytest.raises(d.a.ArtifactError): execute(case)
    assert not list(d.ROOT.rglob("manifest.json"))
    assert not case.docker.calls


def test_drift_reproduction_run_35120908258_without_drift_recovery_fails_closed(case):
    # Live BFF serves unadmitted drifted commit from failed deploy, while
    # rollback authority retains ledger previous_backend_sha.
    case.http.source = "dc15751a9b20f8bc0931529d68af8898e691c898"
    with pytest.raises(d.a.ArtifactError, match="public BFF source readback mismatch"):
        execute(case)
    no_replacement(case)
    assert not list(d.ROOT.rglob("manifest.json"))


@pytest.mark.parametrize("failure,expected_match", [
    ("bff-500", "public BFF source readback mismatch"),
    ("bff-invalid-json", "invalid JSON"),
    ("third-party-sha", "public BFF source readback mismatch"),
    ("permissive-stub", "public BFF strict auth posture mismatch"),
    ("auth-viewer-denied", "authenticated viewer readback failed"),
    ("fe-manifest-tampered", "FE manifest is not a qualified release"),
])
def test_driver_fail_closed_cases(case, failure, expected_match):
    if failure == "bff-500":
        case.http.version_failure = (500, b'{"error":"internal"}')
    elif failure == "bff-invalid-json":
        case.http.version_failure = (200, b'not-json')
    elif failure == "third-party-sha":
        case.http.source = "e" * 40
    elif failure == "permissive-stub":
        real_request = case.http.request
        def patched_request(method, url, *, headers=None, body=None):
            status, data = real_request(method, url, headers=headers, body=body)
            if "/bff/version" in url:
                parsed = json.loads(data)
                parsed["config_posture"] = {"auth_stub": True, "auth_mode": "permissive"}
                return 200, json.dumps(parsed).encode()
            return status, data
        case.http.request = patched_request
    elif failure == "auth-viewer-denied":
        real_request = case.http.request
        def patched_request(method, url, *, headers=None, body=None):
            if "/bff/me" in url:
                return 403, b'{"error":"forbidden"}'
            return real_request(method, url, headers=headers, body=body)
        case.http.request = patched_request
    elif failure == "fe-manifest-tampered":
        (case.release / "deployment.json").write_text('{"tampered": true}')

    with pytest.raises(d.a.ArtifactError, match=expected_match):
        execute(case)
    no_replacement(case)


def test_predecessor_without_dev_login_registry_is_recorded_not_claimed(case):
    # Hosted dev after the 2026-09-17 rollback drill: the served predecessor
    # declares an empty dedicated identity registry, so no credential can
    # resolve a viewer and every later release would otherwise be stranded.
    case.http.dev_login_enabled = False
    seal(case)
    result = execute(case, "verify")
    assert result["public"]["dev_login_enabled"] is False
    assert result["public"]["authenticated_viewer_readback_verified"] is False
    assert result["public"]["strict_auth_denials_verified"] is True
    assert result["public"]["fe_manifest_bytes_verified"] is True
    assert not any(url.endswith("/bff/auth/dev-login") for _, url, _, _ in case.http.calls)


def test_declared_dev_login_absence_never_relaxes_strict_denials(case):
    case.http.dev_login_enabled = False
    real_request = case.http.request
    def patched_request(method, url, *, headers=None, body=None):
        if "/bff/me" in url:
            return 200, json.dumps(case.http.me).encode()
        return real_request(method, url, headers=headers, body=body)
    case.http.request = patched_request
    with pytest.raises(d.a.ArtifactError, match="strict auth negative probe"):
        execute(case)
    no_replacement(case)


@pytest.mark.parametrize("declared", [None, "false", 0, "no"])
def test_only_a_literal_false_skips_the_viewer_probe(case, declared):
    case.http.dev_login_enabled = declared
    case.http.login["meta"]["identity"] = "operator_a"
    with pytest.raises(d.a.ArtifactError, match="dedicated viewer identity"):
        execute(case)
    no_replacement(case)


def test_restore_never_skips_the_viewer_readback(case):
    case.http.dev_login_enabled = False
    seal(case)
    case.http.login["meta"]["identity"] = "operator_a"
    with pytest.raises(d.a.ArtifactError, match="dedicated viewer identity"):
        execute(case, "restore")
    assert any(url.endswith("/bff/auth/dev-login") for _, url, _, _ in case.http.calls)


def deploy_candidate_frontend(case):
    store = case.args.fe_release_store
    candidate_release = store / "accepted-candidate"
    candidate_release.mkdir(exist_ok=True)
    (candidate_release / "index.html").write_text("fixture candidate FE")
    manifest = candidate_release / "deployment.json"
    manifest.write_text(json.dumps({
        "schemaVersion": 1, "repository": "ajoe734/execute-plans", "app": "execute-plans",
        "sourceBranch": "dev", "bffCommitEvidence": True, "deploymentState": "accepted",
        "frontendSha": case.args.candidate_frontend_sha, "bffCommit": case.args.candidate_backend_sha,
        "artifactDigestSha256": d.a.frontend_dist_digest(candidate_release)
    }))
    case.args.fe_live_link.unlink(missing_ok=True)
    case.args.fe_live_link.symlink_to(candidate_release)
    case.http.manifest = manifest
    return candidate_release


def test_sealed_final_artifact_return_roundtrip(case):
    captured = seal(case)
    baseline_folder = Path(captured["manifest_path"]).parent
    candidate_bundle_path = baseline_folder / "candidate-bundle.json"
    assert candidate_bundle_path.is_file()
    candidate_bundle = json.loads(candidate_bundle_path.read_bytes())
    assert candidate_bundle["schema_version"] == d.a.SCHEMA
    assert candidate_bundle["source_sha"] == case.args.candidate_backend_sha
    for service, row in case.docker.built.items():
        assert candidate_bundle["services"][service]["image_id"] == row["image_id"]
        archive_entry = candidate_bundle["archives"][row["image_id"]]
        assert (d.ROOT / "images" / archive_entry["name"]).is_file()

    deploy_candidate_frontend(case)
    for service, row in case.docker.built.items():
        case.docker.containers[service]["image_id"] = row["image_id"]
    case.http.source = case.args.candidate_backend_sha

    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    case.args.scope = "images"  # opt-in roundtrip: seal steady expectation at final verify
    case.args.roundtrip_steady = True
    verify_res = execute(case, "verify")
    case.args.scope = "auto"
    case.args.roundtrip_steady = False
    assert verify_res["image_readback_verified"] is True
    assert verify_res["frontend"]["frontend_sha"] == case.args.candidate_frontend_sha
    assert verify_res["images"] == {s: r["image_id"] for s, r in case.docker.built.items()}
    no_replacement(case)

    case.args.fe_live_link.unlink(missing_ok=True)
    case.args.fe_live_link.symlink_to(case.release)
    case.http.manifest = case.release / "deployment.json"
    case.args.compose_file = case.baseline_compose
    case.args.target = "baseline"
    baseline_restore_res = execute(case, "restore")
    assert baseline_restore_res["image_readback_verified"] is True
    assert all(row["image_id"] == IDS[i] for i, row in enumerate(case.docker.containers.values()))

    deploy_candidate_frontend(case)
    case.args.compose_file = case.docker.candidate_compose
    case.docker.calls.clear()

    pruned_image = case.docker.built["operator-bff"]["image_id"]
    del case.docker.images[pruned_image]

    case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]
    case.args.fe_target = verify_res["frontend"]["target"]
    final_res = execute(case, "restore-final")
    assert final_res["operation"] == "restore-final"
    assert final_res["image_readback_verified"] is True
    assert final_res["frontend"]["frontend_sha"] == case.args.candidate_frontend_sha
    assert final_res["frontend"]["backend_sha"] == case.args.candidate_backend_sha
    assert final_res["images"] == {s: r["image_id"] for s, r in case.docker.built.items()}
    assert final_res["public"]["source_sha"] == case.args.candidate_backend_sha
    assert final_res["public"]["authenticated_viewer_readback_verified"] is True

    load_calls = [call for call in case.docker.calls if call[:2] == ("image", "load")]
    assert len(load_calls) == 1
    archive_name = candidate_bundle["archives"][pruned_image]["name"]
    assert load_calls[0][-1] == str(d.ROOT / "images" / archive_name)

    up_calls = [call for call in case.docker.calls if call[0] == "compose" and "up" in call]
    assert len(up_calls) == 1
    up_args = up_calls[0]
    assert "--no-build" in up_args
    assert "--pull" in up_args and up_args[up_args.index("--pull") + 1] == "never"
    assert "--no-deps" in up_args
    assert "--force-recreate" in up_args

    assert not any(call[0] in ("build", "pull") or call[:2] == ("image", "pull") or call[:2] == ("image", "build")
                   for call in case.docker.calls)


def test_restore_target_final_matches_restore_final(case):
    seal(case)
    deploy_candidate_frontend(case)
    for service, row in case.docker.built.items():
        case.docker.containers[service]["image_id"] = row["image_id"]
    case.http.source = case.args.candidate_backend_sha
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    case.args.scope = "images"
    case.args.roundtrip_steady = True
    verify_res = execute(case, "verify")
    case.args.scope = "auto"
    case.args.roundtrip_steady = False
    case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]
    case.args.fe_target = verify_res["frontend"]["target"]
    res = execute(case, "restore")
    assert res["image_readback_verified"] is True
    assert res["frontend"]["frontend_sha"] == case.args.candidate_frontend_sha


@pytest.mark.parametrize("failure", [
    "missing_bundle", "tampered_bundle", "missing_archive", "tampered_archive",
    "compose_mismatch", "wrong_fe", "cas_foreign_container", "owner_drift",
    "permissive_auth", "unhealthy_bff", "wrong_public_source"
])
def test_restore_final_fail_closed_conditions(case, monkeypatch, failure):
    captured = seal(case)
    folder = Path(captured["manifest_path"]).parent
    deploy_candidate_frontend(case)
    for service, row in case.docker.built.items():
        case.docker.containers[service]["image_id"] = row["image_id"]
    case.http.source = case.args.candidate_backend_sha
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    verify_res = execute(case, "verify")
    case.docker.calls.clear()
    case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]
    case.args.fe_target = verify_res["frontend"]["target"]

    if failure == "missing_bundle":
        (folder / "candidate-bundle.json").unlink()
    elif failure == "tampered_bundle":
        (folder / "candidate-bundle.json").write_bytes(b"tampered bundle")
    elif failure == "missing_archive":
        bundle = json.loads((folder / "candidate-bundle.json").read_bytes())
        archive_name = next(iter(bundle["archives"].values()))["name"]
        (d.ROOT / "images" / archive_name).unlink()
    elif failure == "tampered_archive":
        bundle = json.loads((folder / "candidate-bundle.json").read_bytes())
        archive_name = next(iter(bundle["archives"].values()))["name"]
        (d.ROOT / "images" / archive_name).write_bytes(b"tampered archive bytes")
    elif failure == "compose_mismatch":
        case.docker.candidate_compose.write_text("services: {drift: {}}\n")
    elif failure == "wrong_fe":
        case.args.fe_live_link.unlink()
        case.args.fe_live_link.symlink_to(case.release)
    elif failure == "cas_foreign_container":
        case.docker.containers["operator-bff"]["image_id"] = "sha256:" + "9" * 64
    elif failure == "owner_drift":
        case.docker.owner_drift = True
    elif failure == "permissive_auth":
        monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    elif failure == "unhealthy_bff":
        case.http.fail = "/health"
    elif failure == "wrong_public_source":
        case.http.source = "9" * 40

    with pytest.raises(d.a.ArtifactError):
        execute(case, "restore-final")
    if failure in ("owner_drift", "unhealthy_bff"):
        assert any(call[0] == "compose" and "up" in call for call in case.docker.calls)
    else:
        no_replacement(case)


def test_restore_final_rejects_tampered_fe_even_when_deployment_json_self_digest_rewritten(case):
    seal(case)
    final_dir = deploy_candidate_frontend(case)
    for service, row in case.docker.built.items():
        case.docker.containers[service]["image_id"] = row["image_id"]
    case.http.source = case.args.candidate_backend_sha
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    verify_res = execute(case, "verify")
    case.docker.calls.clear()
    case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]

    (final_dir / "index.html").write_text("SOURCE-ONLY-TAMPERED-POST-SEAL-FINAL-BYTES")
    p = final_dir / "deployment.json"
    doc = json.loads(p.read_bytes())
    doc["artifactDigestSha256"] = d.a.frontend_dist_digest(final_dir)
    p.write_text(json.dumps(doc))

    with pytest.raises(d.a.ArtifactError) as exc_info:
        execute(case, "restore-final")
    assert "FE exact artifact/target mismatch" in str(exc_info.value) or "FE dist digest mismatch" in str(exc_info.value)
    no_replacement(case)


def test_restore_final_rejects_tampered_archive_even_when_candidate_bundle_rewritten(case):
    captured = seal(case)
    folder = Path(captured["manifest_path"]).parent
    deploy_candidate_frontend(case)
    for service, row in case.docker.built.items():
        case.docker.containers[service]["image_id"] = row["image_id"]
    case.http.source = case.args.candidate_backend_sha
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    verify_res = execute(case, "verify")
    case.docker.calls.clear()
    case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]

    bundlepath = folder / "candidate-bundle.json"
    doc = json.loads(bundlepath.read_bytes())
    image_id = next(iter(doc["archives"]))
    entry = doc["archives"][image_id]
    p = d.ROOT / "images" / entry["name"]
    raw = p.read_bytes() + b"\nSOURCE-ONLY-ARCHIVE-BYTE-TAMPER\n"
    digest = hashlib.sha256(raw).hexdigest()
    name = image_id.removeprefix("sha256:") + "-" + digest + ".tar"
    new = p.parent / name
    new.write_bytes(raw)
    entry.update(name=name, sha256=digest, size=len(raw))
    bundlepath.write_bytes(d.a.manifest_bytes(doc))

    (folder / "candidate-bundle.sha256").write_text(hashlib.sha256(d.a.manifest_bytes(doc)).hexdigest())

    with pytest.raises(d.a.ArtifactError) as exc_info:
        execute(case, "restore-final")
    assert "candidate bundle bytes mismatch" in str(exc_info.value)
    no_replacement(case)


def test_verify_target_final_does_not_publish_fe_seal_on_gate_failure(case):
    captured = seal(case)
    folder = Path(captured["manifest_path"]).parent
    deploy_candidate_frontend(case)
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    case.http.fail = "/health"
    with pytest.raises(d.a.ArtifactError):
        execute(case, "verify")
    assert not (folder / "candidate-frontend.json").exists()


def test_failed_final_verify_retains_unqualified_candidate_fe_capture(case):
    captured = seal(case)
    folder = Path(captured["manifest_path"]).parent
    deploy_candidate_frontend(case)
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    case.http.fail = "/health"
    with pytest.raises(d.a.ArtifactError):
        execute(case, "verify")
    assert not (folder / "candidate-frontend.json").exists()
    retained = json.loads((folder / d.CAPTURED_FE).read_bytes())
    assert set(retained) == {"target", "dist_sha256", "manifest_sha256", "frontend_sha", "backend_sha"}
    assert retained == d.a.capture_frontend(
        release_store=case.args.fe_release_store, live_link=case.args.fe_live_link,
        frontend_sha=case.args.candidate_frontend_sha, backend_sha=case.args.candidate_backend_sha)
    with pytest.raises(d.a.ArtifactError, match="candidate frontend seal is missing"):
        execute(case, "restore-final")


def test_restore_final_fails_closed_on_unsealed_v1_candidate_receipt(case):
    captured = seal(case)
    folder = Path(captured["manifest_path"]).parent
    deploy_candidate_frontend(case)
    for service, row in case.docker.built.items():
        case.docker.containers[service]["image_id"] = row["image_id"]
    case.http.source = case.args.candidate_backend_sha
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    verify_res = execute(case, "verify")
    case.docker.calls.clear()
    case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]

    rec_path = folder / "candidate-images.json"
    doc = json.loads(rec_path.read_bytes())
    doc["schema_version"] = "pantheon.dev-candidate-image-admission.v1"
    doc.pop("candidate_bundle_sha256", None)
    raw = d.a.manifest_bytes(doc)
    rec_path.write_bytes(raw)
    case.args.candidate_image_manifest_sha256 = hashlib.sha256(raw).hexdigest()

    with pytest.raises(d.a.ArtifactError, match="unsealed v1"):
        execute(case, "restore-final")
    no_replacement(case)


def test_restore_final_rejects_tampered_candidate_frontend_seal(case):
    captured = seal(case)
    folder = Path(captured["manifest_path"]).parent
    deploy_candidate_frontend(case)
    for service, row in case.docker.built.items():
        case.docker.containers[service]["image_id"] = row["image_id"]
    case.http.source = case.args.candidate_backend_sha
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    verify_res = execute(case, "verify")
    case.docker.calls.clear()
    case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]

    fe_seal = folder / "candidate-frontend.json"
    doc = json.loads(fe_seal.read_bytes())
    doc["dist_sha256"] = "0" * 64
    fe_seal.write_bytes(d.a.manifest_bytes(doc))

    with pytest.raises(d.a.ArtifactError, match="candidate frontend differs from sealed FE"):
        execute(case, "restore-final")
    no_replacement(case)


@pytest.mark.parametrize("mismatch", ["manifest", "dist"])
def test_restore_final_rejects_cli_fe_digest_mismatches(case, mismatch):
    captured = seal(case)
    deploy_candidate_frontend(case)
    for service, row in case.docker.built.items():
        case.docker.containers[service]["image_id"] = row["image_id"]
    case.http.source = case.args.candidate_backend_sha
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    verify_res = execute(case, "verify")
    case.docker.calls.clear()

    case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]
    if mismatch == "manifest":
        case.args.fe_manifest_sha256 = "0" * 64
    else:
        case.args.fe_dist_sha256 = "0" * 64

    with pytest.raises(d.a.ArtifactError, match="candidate FE .* digest mismatch"):
        execute(case, "restore-final")
    no_replacement(case)


@pytest.mark.parametrize("missing", ["manifest", "dist", "both"])
def test_restore_final_rejects_missing_fe_digests(case, missing):
    captured = seal(case)
    deploy_candidate_frontend(case)
    for service, row in case.docker.built.items():
        case.docker.containers[service]["image_id"] = row["image_id"]
    case.http.source = case.args.candidate_backend_sha
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    verify_res = execute(case, "verify")
    case.docker.calls.clear()

    if missing != "manifest" and missing != "both":
        case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    if missing != "dist" and missing != "both":
        case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]

    with pytest.raises(d.a.ArtifactError, match="candidate FE .* digest mismatch"):
        execute(case, "restore-final")
    no_replacement(case)


def test_restore_final_rejects_tampered_fe_even_when_adjacent_seal_rewritten(case):
    captured = seal(case)
    folder = Path(captured["manifest_path"]).parent
    final_dir = deploy_candidate_frontend(case)
    for service, row in case.docker.built.items():
        case.docker.containers[service]["image_id"] = row["image_id"]
    case.http.source = case.args.candidate_backend_sha
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    verify_res = execute(case, "verify")
    sealed_fe = verify_res["frontend"]
    case.docker.calls.clear()

    (final_dir / "index.html").write_text("SOURCE-ONLY-TAMPERED-POST-SEAL-FINAL-BYTES")
    p = final_dir / "deployment.json"
    doc = json.loads(p.read_bytes())
    doc["artifactDigestSha256"] = d.a.frontend_dist_digest(final_dir)
    p.write_text(json.dumps(doc))

    newly_observed = d.a.capture_frontend(
        release_store=case.args.fe_release_store, live_link=case.args.fe_live_link,
        frontend_sha=case.args.candidate_frontend_sha, backend_sha=case.args.candidate_backend_sha)
    (folder / "candidate-frontend.json").write_bytes(d.a.manifest_bytes(newly_observed))

    case.args.fe_manifest_sha256 = sealed_fe["manifest_sha256"]
    case.args.fe_dist_sha256 = sealed_fe["dist_sha256"]

    with pytest.raises(d.a.ArtifactError, match="candidate FE manifest digest mismatch"):
        execute(case, "restore-final")
    no_replacement(case)


def test_public_get_transient_timeout_settles_and_completes_readback(case):
    seal(case)
    case.http.calls.clear()
    case.docker.calls.clear()
    original_request = case.http.request
    attempt_count = 0

    def flappy_request(method, url, **kwargs):
        nonlocal attempt_count
        path = d.urllib.parse.urlsplit(url).path
        if method == "GET" and path == "/health":
            attempt_count += 1
            if attempt_count == 1:
                raise TimeoutError("fixture-private-transient-timeout")
        return original_request(method, url, **kwargs)

    case.http.request = flappy_request
    result = execute(case, "restore")
    assert attempt_count == 2
    assert result["public"]["source_sha"] == case.args.previous_backend_sha
    assert result["public"]["authenticated_viewer_readback_verified"] is True
    assert "fixture-private" not in json.dumps(result)
    compose_ups = [c for c in case.docker.calls if c[0] == "compose" and "up" in c]
    assert len(compose_ups) == 1


def test_public_get_transient_urllib_timeout_settles_and_completes_readback(case):
    seal(case)
    case.http.calls.clear()
    original_request = case.http.request
    attempt_count = 0

    def flappy_request(method, url, **kwargs):
        nonlocal attempt_count
        path = d.urllib.parse.urlsplit(url).path
        if method == "GET" and path == "/bff/version":
            attempt_count += 1
            if attempt_count == 1:
                raise d.urllib.error.URLError(TimeoutError("fixture-private-socket-timeout"))
        return original_request(method, url, **kwargs)

    case.http.request = flappy_request
    result = execute(case, "verify")
    assert attempt_count == 2
    assert result["public"]["source_sha"] == case.args.previous_backend_sha
    assert result["public"]["authenticated_viewer_readback_verified"] is True


def test_public_get_persistent_timeout_fails_at_bound_without_extra_attempts(case):
    seal(case)
    case.http.calls.clear()
    original_request = case.http.request
    attempts = 0

    def timeout_request(method, url, **kwargs):
        nonlocal attempts
        path = d.urllib.parse.urlsplit(url).path
        if method == "GET" and path == "/health":
            attempts += 1
            raise TimeoutError("fixture-private-persistent-timeout")
        return original_request(method, url, **kwargs)

    case.http.request = timeout_request
    with pytest.raises(TimeoutError, match="fixture-private-persistent-timeout"):
        execute(case, "restore")
    assert attempts == 3


@pytest.mark.parametrize("bad_field,expected_err", [
    ("health_500", "BFF health readback failed"),
    ("version_source", "public BFF source readback mismatch"),
    ("auth_posture", "public BFF strict auth posture mismatch"),
])
def test_public_bad_identity_or_status_or_auth_fails_immediately_without_retry(case, bad_field, expected_err):
    seal(case)
    case.http.calls.clear()
    original_request = case.http.request
    version_attempts = 0
    health_attempts = 0

    def failing_request(method, url, **kwargs):
        nonlocal version_attempts, health_attempts
        path = d.urllib.parse.urlsplit(url).path
        if path == "/health":
            health_attempts += 1
            if bad_field == "health_500":
                return 500, b'{"error":"fail"}'
        elif path == "/bff/version":
            version_attempts += 1
            if bad_field == "version_source":
                return 200, json.dumps({"source_commit_sha": "0" * 40, "config_posture": {"auth_stub": False, "auth_mode": "strict"}}).encode()
            elif bad_field == "auth_posture":
                return 200, json.dumps({"source_commit_sha": case.args.previous_backend_sha, "config_posture": {"auth_stub": True, "auth_mode": "strict"}}).encode()
        return original_request(method, url, **kwargs)

    case.http.request = failing_request
    with pytest.raises(d.a.ArtifactError, match=expected_err):
        execute(case, "verify")
    if bad_field == "health_500":
        assert health_attempts == 1
    elif bad_field in ("version_source", "auth_posture"):
        assert version_attempts == 1


def test_public_login_post_timeout_is_never_retried(case):
    seal(case)
    case.http.calls.clear()
    original_request = case.http.request
    post_attempts = 0

    def timeout_post(method, url, **kwargs):
        nonlocal post_attempts
        path = d.urllib.parse.urlsplit(url).path
        if method == "POST" and path == "/bff/auth/dev-login":
            post_attempts += 1
            raise TimeoutError("fixture-private-post-timeout")
        return original_request(method, url, **kwargs)

    case.http.request = timeout_post
    with pytest.raises(TimeoutError, match="fixture-private-post-timeout"):
        execute(case, "restore")
    assert post_attempts == 1


def test_public_get_lease_loss_cancels_between_attempts(case):
    seal(case)
    case.http.calls.clear()
    original_request = case.http.request
    attempt_count = 0

    def fail_with_timeout_and_arm_barrier(method, url, **kwargs):
        nonlocal attempt_count
        path = d.urllib.parse.urlsplit(url).path
        if method == "GET" and path == "/health":
            attempt_count += 1
            case.barrier.fail_at = case.barrier.calls + 1
            raise TimeoutError("fixture-transient-timeout")
        return original_request(method, url, **kwargs)

    case.http.request = fail_with_timeout_and_arm_barrier
    with pytest.raises(d.a.ArtifactError, match="fixture cancellation"):
        execute(case, "restore")
    assert attempt_count == 1


def test_main_reports_actual_restore_public_timeout_without_secret_leak(case, monkeypatch, capsys):
    seal(case)
    case.args.command = "restore"
    case.args.guard_channel_fd = 9
    case.args.guard_max_silence_seconds = 10
    monkeypatch.setattr(d, "parse_args", lambda _argv: case.args)
    monkeypatch.setattr(d, "CancellationBarrier", lambda *_args, **_kwargs: case.barrier)
    monkeypatch.setattr(d, "GuardedDocker", lambda _barrier: case.docker)
    monkeypatch.setattr(d, "HTTP", lambda: case.http)

    original_request = case.http.request
    def timeout_health(method, url, **kwargs):
        path = d.urllib.parse.urlsplit(url).path
        if method == "GET" and path == "/health":
            raise TimeoutError("fixture-private-persistent-timeout")
        return original_request(method, url, **kwargs)

    case.http.request = timeout_health
    assert d.main([]) == 124
    output = capsys.readouterr()
    row = json.loads(output.err)
    assert row["failure_stage"] == "restore"
    assert row["failure_kind"] == "timeout"
    assert row["exit_code"] == 124
    assert row["failure_location"].startswith("dev_release_artifact_driver.py:")
    assert "fixture-private" not in output.err










# --- Whole-stack compensation plumbing ------------------------------------

def _drifted_candidate(case, *, owners=d.OWNERS):
    for service, row in case.docker.containers.items():
        row["image_id"] = case.docker.built[service]["image_id"]
    for index, service in enumerate(owners):
        if case.docker.owners.get(service) is None:
            continue
        cand_image = f"sha256:{index + 20:02x}" + "c" * 62
        case.docker.images[cand_image] = {"id": cand_image, "revision": case.args.candidate_backend_sha, "repo_digests": None}
        case.docker.owners[service] = {
            "container_id": f"{index + 150:064x}",
            "image_id": cand_image,
            "started_at": "2026-09-09T00:00:30Z",
            "restart_count": 0,
        }
    case.http.source = case.args.candidate_backend_sha


def test_capture_seals_a_versioned_stack_baseline_beside_the_unchanged_three_image_bundle(case):
    captured = seal(case)["manifest"]
    assert captured["schema_version"] == d.OUTER_SCHEMA_V2
    assert captured["image_bundle"]["schema_version"] == d.a.SCHEMA
    assert set(captured["image_bundle"]["services"]) == set(d.a.SERVICES)
    stack = captured["stack_baseline"]
    assert stack["schema_version"] == d.a.STACK_SCHEMA
    assert set(stack["services"]) == set(d.a.SERVICES) | set(d.OWNERS)
    assert {s: stack["services"][s]["image_id"] for s in d.a.SERVICES} == dict(zip(d.a.SERVICES, IDS))
    assert {s: stack["services"][s]["image_id"] for s in d.OWNERS} == {s: IDS[0] for s in d.OWNERS}


def test_baseline_restore_defaults_to_whole_stack_and_images_scope_keeps_three(case, monkeypatch):
    monkeypatch.setattr(d, "_roundtrip_leg_readback", lambda *a, **k: None)  # steady readback covered separately
    seal(case)
    _drifted_candidate(case)
    result = execute(case, "restore")
    assert set(result["stack"]["services"]) == set(d.a.SERVICES) | set(d.OWNERS)
    assert all(row["baseline_image_id"] == row["observed_image_id"] for row in result["stack"]["services"].values())
    _drifted_candidate(case)
    case.args.scope = "images"
    case.args.roundtrip_steady = True
    assert "stack" not in execute(case, "restore")


def test_capture_writes_the_whole_env_to_one_private_file_and_uploads_only_hashes(case):
    secret = "j" * 40
    case.docker.issuer_env = {"PANTHEON_ENV": "dev", "PANTHEON_DEV_BFF_TENANT_ID": "tenant-dev",
                              "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true", "PANTHEON_DEV_BFF_JWT_SECRET": secret}
    result = execute(case)
    stack = result["manifest"]["stack_baseline"]
    path = d.ROOT / d.a.RESTORE_ENV_NAME
    assert [entry.name for entry in d.ROOT.glob(d.a.RESTORE_ENV_NAME)] == [d.a.RESTORE_ENV_NAME]   # a cap of one file
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    document = json.loads(path.read_text())
    assert document["identity"] == {"run_id": case.args.run_id, "attempt": case.args.attempt,
                                    "candidate_id": case.args.candidate_id}
    # The file holds the whole env of every captured service; the manifest only its hash.
    assert set(document["services"]) == set(stack["services"])
    assert document["services"][d.OWNERS[-1]]["PANTHEON_DEV_BFF_JWT_SECRET"] == secret
    for service, row in stack["services"].items():
        assert row["env_sha256"] == d.a.env_digest(document["services"][service])
    # Nothing of it reaches the sealed/uploaded manifest or the result document.
    assert secret not in json.dumps(result) and "PANTHEON_DEV_BFF_JWT_SECRET" not in json.dumps(result)
    assert secret not in (Path(result["manifest_path"]).read_text())


def test_restore_without_the_env_file_stops_before_any_mutation(case, monkeypatch):
    monkeypatch.setattr(d, "_roundtrip_leg_readback", lambda *a, **k: None)
    seal(case)
    _drifted_candidate(case)
    (d.ROOT / d.a.RESTORE_ENV_NAME).unlink()
    with pytest.raises(d.a.ArtifactError, match="restore environment file is unavailable"):
        execute(case, "restore")
    assert not [call for call in case.docker.calls if call[0] == "compose" and "up" in call]


def test_restore_refuses_another_runs_env_file_by_hash_before_any_mutation(case, monkeypatch):
    """Isolation: a file left by a different capture cannot be applied to this baseline."""
    monkeypatch.setattr(d, "_roundtrip_leg_readback", lambda *a, **k: None)
    seal(case)
    _drifted_candidate(case)
    other = {"run_id": "999", "attempt": "1", "candidate_id": "e" * 64}
    foreign = json.loads((d.ROOT / d.a.RESTORE_ENV_NAME).read_text())["services"]
    foreign["operator-bff"]["GIT_SHA"] = "0" * 40
    d.a.write_restore_env(d.ROOT, foreign, identity=other)
    with pytest.raises(d.a.StackError) as caught:
        execute(case, "restore")
    assert caught.value.services == ("operator-bff",)
    assert not [call for call in case.docker.calls if call[0] == "compose" and "up" in call]


def test_next_capture_overwrites_a_dead_runners_file_and_sweeps_its_stages(case):
    stale = {"run_id": "1", "attempt": "1", "candidate_id": "9" * 64}
    d.a.write_restore_env(d.ROOT, {"old-service": {"OLD_SECRET": "stale"}}, identity=stale)
    _, images, _ = d._layout(case.args)
    stage = images / ".restore-dead"
    images.mkdir(mode=0o700)
    stage.mkdir(mode=0o700)
    d.a.write_override(stage / "images.json", {"operator-bff": {"environment": STEADY_BFF}})
    (d.ROOT / ".restoreenv-tmp-dead").write_text("partial capture")
    execute(case)
    document = json.loads((d.ROOT / d.a.RESTORE_ENV_NAME).read_text())
    assert document["identity"]["run_id"] == case.args.run_id and "old-service" not in document["services"]
    assert "OLD_SECRET" not in (d.ROOT / d.a.RESTORE_ENV_NAME).read_text()
    assert not list(images.glob(".restore-*"))
    assert not list(d.ROOT.glob(".restore-*")) and not list(d.ROOT.glob(".restoreenv-tmp-*"))


def test_env_file_survives_a_successful_restore_for_a_later_compensation_in_the_same_job(case, monkeypatch):
    """AC5: only the workflow's end-of-switch step removes it; the driver keeps it for compensation."""
    monkeypatch.setattr(d, "_roundtrip_leg_readback", lambda *a, **k: None)
    seal(case)
    before = (d.ROOT / d.a.RESTORE_ENV_NAME).read_bytes()
    _drifted_candidate(case)
    execute(case, "restore")
    assert (d.ROOT / d.a.RESTORE_ENV_NAME).read_bytes() == before
    assert not list(d.ROOT.glob(".restore-*"))
    assert not list(d._layout(case.args)[1].glob(".restore-*"))


def test_switch_cleanup_removes_interrupted_driver_override(case, monkeypatch):
    captured = seal(case)["manifest"]
    _drifted_candidate(case)
    _, images, _ = d._layout(case.args)
    orphan = images / ".restore-interrupted"
    write = d.a.write_override

    def interrupt(path, services):
        write(path, services)
        assert path.parent.parent == images and path.name == "images.json"
        assert "operator-bff" in services and services["operator-bff"]["environment"]
        # Preserve the real private stage outside TemporaryDirectory's normal unwinding.
        path.parent.rename(orphan)
        raise InterruptedError("interrupted during restore")

    monkeypatch.setattr(d.a, "write_override", interrupt)
    with pytest.raises(InterruptedError, match="interrupted during restore"):
        execute(case, "restore")
    identity = captured["identity"]
    assert d.a.remove_restore_env(d.ROOT, dict(identity, attempt="99")) == "foreign"
    assert (orphan / "images.json").is_file()
    assert d.a.remove_restore_env(d.ROOT, identity) == "removed"
    assert not orphan.exists() and not (d.ROOT / d.a.RESTORE_ENV_NAME).exists()
    assert d.a.sweep_restore_stage(d.ROOT) == 0


def test_reproduction_run_42397678868_whole_stack_restore_validates_intended_owner_transitions(case):
    # Distinct per-owner baseline images held on host before capture.
    baseline_owner_images = {}
    for index, service in enumerate(d.OWNERS):
        img = f"sha256:{index + 10:02x}" + "b" * 62
        case.docker.images[img] = {"id": img, "revision": case.args.previous_backend_sha, "repo_digests": None}
        case.docker.owners[service]["image_id"] = img
        baseline_owner_images[service] = img
    captured = seal(case)["manifest"]
    owners_at_capture = {s: dict(r) for s, r in case.docker.owners.items() if r is not None}

    # Candidate rollout replaces all 3 BFF services and all protected owners.
    _drifted_candidate(case, owners=d.OWNERS)
    owners_before = d._owners(case.docker)
    for service in d.OWNERS:
        assert owners_before[service]["image_id"] != baseline_owner_images[service]
        assert owners_before[service]["container_id"] != owners_at_capture[service]["container_id"]

    result = execute(case, "restore")
    owners_after = result["owners"]
    assert result["protected_owners_unchanged"] is True
    # Reproduce why the old `owners_before != owners_after` check failed at line 823:
    # every recreated application owner transitioned from its candidate container/image
    # back to a newly recreated container running its exact sealed stack_baseline image.
    assert owners_before != owners_after
    for service in d.OWNERS:
        assert owners_after[service]["image_id"] == baseline_owner_images[service]
        assert owners_after[service]["image_id"] != owners_before[service]["image_id"]
        assert owners_after[service]["container_id"] != owners_before[service]["container_id"]
        assert owners_after[service]["started_at"] != owners_before[service]["started_at"]
        assert owners_after[service]["restart_count"] == 0
        assert result["stack"]["services"][service] == {
            "baseline_image_id": baseline_owner_images[service],
            "observed_image_id": baseline_owner_images[service],
        }
    # Image-only / verify scope would reject the same owners_before != owners_after delta.
    with pytest.raises(d.a.ArtifactError, match="protected owners changed"):
        d._validate_owners(owners_before, owners_after, scope="images", outer=captured)


def test_whole_stack_restore_mixed_owners_requires_unchanged_identity_for_unrecreated_owners(case):
    for index, service in enumerate(d.OWNERS):
        img = f"sha256:{index + 10:02x}" + "b" * 62
        case.docker.images[img] = {"id": img, "revision": case.args.previous_backend_sha, "repo_digests": None}
        case.docker.owners[service]["image_id"] = img
    seal(case)
    transitioned = ("governance", "deployment", "capital")
    unchanged = tuple(s for s in d.OWNERS if s not in transitioned)
    _drifted_candidate(case, owners=transitioned)
    owners_before = d._owners(case.docker)

    result = execute(case, "restore")
    owners_after = result["owners"]
    for service in transitioned:
        assert owners_after[service]["image_id"] != owners_before[service]["image_id"]
        assert owners_after[service]["container_id"] != owners_before[service]["container_id"]
        assert owners_after[service]["restart_count"] == 0
    for service in unchanged:
        assert owners_after[service] == owners_before[service]


def test_whole_stack_restore_accepts_stopped_baseline_owner_started_in_place(case):
    seal(case)
    _drifted_candidate(case, owners=("governance",))
    case.docker.owner_status["registry"] = {"status": "exited", "health": None}
    owners_before = d._owners(case.docker)

    result = execute(case, "restore")
    owners_after = result["owners"]
    assert owners_after["registry"]["container_id"] == owners_before["registry"]["container_id"]
    assert owners_after["registry"]["image_id"] == owners_before["registry"]["image_id"]
    assert owners_after["registry"]["restart_count"] == 0
    assert owners_after["registry"]["started_at"] != owners_before["registry"]["started_at"]


@pytest.mark.parametrize("fault", [
    "untouched_owner_recreated",
    "untouched_owner_started_at_changed",
    "untouched_owner_restarted",
    "recreated_owner_restarted",
    "recreated_owner_same_cid",
    "recreated_owner_wrong_image",
    "untracked_owner_transition",
])
def test_whole_stack_restore_rejects_unintended_or_invalid_owner_transitions(case, fault):
    for index, service in enumerate(d.OWNERS):
        img = f"sha256:{index + 10:02x}" + "b" * 62
        case.docker.images[img] = {"id": img, "revision": case.args.previous_backend_sha, "repo_digests": None}
        case.docker.owners[service]["image_id"] = img
    seal(case)
    _drifted_candidate(case, owners=("governance",))
    original_call = case.docker.call

    def faulty_call(*args, **kwargs):
        res = original_call(*args, **kwargs)
        if args[0] == "compose" and "up" in args and "governance" in args:
            if fault == "untouched_owner_recreated":
                case.docker.owners["registry"]["container_id"] = "9" * 64
            elif fault == "untouched_owner_started_at_changed":
                case.docker.owners["registry"]["started_at"] = "2026-09-09T09:09:09Z"
            elif fault == "untouched_owner_restarted":
                case.docker.owners["registry"]["restart_count"] = 1
            elif fault == "recreated_owner_restarted":
                case.docker.owners["governance"]["restart_count"] = 1
            elif fault == "recreated_owner_same_cid":
                case.docker.owners["governance"]["container_id"] = f"{150:064x}"
            elif fault == "recreated_owner_wrong_image":
                wrong = "sha256:" + "e" * 64
                case.docker.images[wrong] = {"id": wrong, "revision": case.args.previous_backend_sha, "repo_digests": None}
                case.docker.owners["governance"]["image_id"] = wrong
        return res

    if fault == "untracked_owner_transition":
        # Owner was on candidate image before restore, but compose up did not recreate it;
        # then before _owners(docker) post-check it flips to baseline image out-of-band.
        baseline_gov_img = json.loads(case.args.manifest.read_bytes())["stack_baseline"]["services"]["governance"]["image_id"]
        def untracked(*args, **kwargs):
            if args[0] == "inspect" and args[2] == d.a.STACK_FORMAT and int(args[-1], 16) > len(d.a.SERVICES):
                service, row = next((s, r) for s, r in case.docker.owners.items() if r and r["container_id"] == args[-1])
                if service == "governance":
                    return json.dumps({"service": service, "oneoff": "False", "image_id": baseline_gov_img,
                                       "status": "running", "exit_code": 0, "health_test": ["CMD", "true"], "health": "healthy"})
            if args[0] == "ps" and args[-1].endswith("=governance") and any(c[0] == "compose" and "up" in c for c in case.docker.calls):
                case.docker.owners["governance"] = {
                    "container_id": "8" * 64, "image_id": baseline_gov_img,
                    "started_at": "2026-09-09T00:05:00Z", "restart_count": 0,
                }
            return original_call(*args, **kwargs)
        case.docker.call = untracked
    else:
        case.docker.call = faulty_call

    with pytest.raises(d.a.ArtifactError):
        execute(case, "restore")


@pytest.mark.parametrize("mode", ["verify_baseline", "verify_final", "restore_images_scope", "restore_v1"])
def test_verify_and_image_only_restore_reject_any_owner_transition(case, mode):
    captured = seal(case)
    folder = Path(captured["manifest_path"]).parent
    if mode == "verify_final":
        deploy_candidate_frontend(case)
        for service, row in case.docker.built.items():
            case.docker.containers[service]["image_id"] = row["image_id"]
        case.http.source = case.args.candidate_backend_sha
        case.args.compose_file = case.docker.candidate_compose
        case.args.target = "final"
    elif mode == "restore_images_scope":
        _drifted_candidate(case)
        case.args.scope = "images"
        case.args.roundtrip_steady = True
    elif mode == "restore_v1":
        _drifted_candidate(case, owners=())
        outer = json.loads(case.args.manifest.read_bytes())
        outer["schema_version"] = d.OUTER_SCHEMA
        outer.pop("stack_baseline", None)
        raw = d.a.manifest_bytes(outer)
        (folder / "manifest.json").unlink()
        d._publish(folder / "manifest.json", raw)
        case.args.manifest_sha256 = hashlib.sha256(raw).hexdigest()
        admit_doc = json.loads(case.args.candidate_image_manifest.read_bytes())
        admit_doc["baseline_manifest_sha256"] = case.args.manifest_sha256
        admit_raw = d.a.manifest_bytes(admit_doc)
        case.args.candidate_image_manifest.unlink()
        d._publish(case.args.candidate_image_manifest, admit_raw)
        case.args.candidate_image_manifest_sha256 = hashlib.sha256(admit_raw).hexdigest()

    original_owners = d._owners
    calls = 0

    def mutated_second_read(docker):
        nonlocal calls
        calls += 1
        res = original_owners(docker)
        if calls == 2:
            res["governance"] = {**res["governance"], "container_id": "7" * 64, "started_at": "2026-09-09T00:09:00Z"}
        return res

    case.docker_owners_patch = mutated_second_read
    d._owners = mutated_second_read
    try:
        with pytest.raises(d.a.ArtifactError, match="protected owners changed"):
            execute(case, "verify" if mode.startswith("verify") else "restore")
    finally:
        d._owners = original_owners


@pytest.mark.parametrize("malformed", [
    "missing_required_owner",
    "owner_completed_state",
    "issuer_present_in_baseline_missing_after",
    "issuer_missing_in_baseline_present_after",
    "missing_cas",
    "readback_mismatch",
])
def test_validate_owners_rejects_malformed_baseline_and_unverified_context(case, malformed):
    captured = seal(case)["manifest"]
    owners = d._owners(case.docker)
    restored = {
        "stack": {
            "scope": "stack",
            "services": {s: {"baseline_image_id": r["image_id"], "observed_image_id": r["image_id"]}
                         for s, r in captured["stack_baseline"]["services"].items()},
            "candidate_only_stopped": [],
        },
        "recreated_services": list(d.a.SERVICES),
        "started_services": [],
    }
    cas = SimpleNamespace(recreated_services=set(d.a.SERVICES), started_containers=set())
    if malformed == "missing_required_owner":
        del captured["stack_baseline"]["services"]["governance"]
    elif malformed == "owner_completed_state":
        captured["stack_baseline"]["services"]["governance"]["state"] = "completed"
        captured["stack_baseline"]["services"]["governance"]["has_healthcheck"] = False
    elif malformed == "issuer_present_in_baseline_missing_after":
        owners["dev-paper-principal-issuer"] = None
    elif malformed == "issuer_missing_in_baseline_present_after":
        del captured["stack_baseline"]["services"]["dev-paper-principal-issuer"]
        del restored["stack"]["services"]["dev-paper-principal-issuer"]
    elif malformed == "missing_cas":
        cas = None
    elif malformed == "readback_mismatch":
        restored["stack"]["services"]["governance"]["observed_image_id"] = "sha256:" + "9" * 64

    with pytest.raises(d.a.ArtifactError):
        d._validate_owners(owners, owners, scope="stack", outer=captured, restored=restored, cas=cas)


def test_restore_final_and_verify_never_use_whole_stack_scope(case):
    outer = {"schema_version": d.OUTER_SCHEMA_V2}
    assert d.resolve_scope("auto", "restore", False, outer) == "stack"
    assert d.resolve_scope("auto", "restore", True, outer) == "images"
    assert d.resolve_scope("auto", "restore-final", True, outer) == "images"
    assert d.resolve_scope("auto", "verify", False, outer) == "images"
    assert d.resolve_scope("auto", "restore", False, {"schema_version": d.OUTER_SCHEMA}) == "images"
    for command, final, schema in (("restore-final", True, d.OUTER_SCHEMA_V2), ("verify", False, d.OUTER_SCHEMA_V2),
                                   ("restore", True, d.OUTER_SCHEMA_V2), ("restore", False, d.OUTER_SCHEMA)):
        with pytest.raises(d.a.ArtifactError):
            d.resolve_scope("stack", command, final, {"schema_version": schema})
    with pytest.raises(d.a.ArtifactError):
        d.resolve_scope("everything", "restore", False, outer)


def test_whole_stack_failure_prints_only_validated_service_names(case, monkeypatch, capsys):
    def mixed(*_args, **_kwargs):
        raise d.a.StackMixedError("stack is mixed: private-detail", ["svc-17", "svc-03"])
    case.args.guard_channel_fd = 9
    case.args.guard_max_silence_seconds = 10
    monkeypatch.setattr(d, "parse_args", lambda _argv: case.args)
    monkeypatch.setattr(d, "CancellationBarrier", lambda *_args, **_kwargs: case.barrier)
    monkeypatch.setattr(d, "GuardedDocker", lambda _barrier: case.docker)
    monkeypatch.setattr(d, "HTTP", lambda: case.http)
    monkeypatch.setattr(d, "run", mixed)
    case.args.command = "restore"
    assert d.main([]) == 75
    output = capsys.readouterr()
    assert output.out == d.MIXED_MARKER + '{"kind": "mixed", "services": ["svc-03", "svc-17"]}\n'
    assert "private-detail" not in output.out + output.err


def test_main_whole_stack_owner_transition_publishes_readback_only_when_valid(case, monkeypatch, capsys):
    from scripts import dev_artifact_compensation_evidence as comp

    captured = seal(case)
    _drifted_candidate(case)
    case.args.command = "restore"
    case.args.guard_channel_fd = 9
    case.args.guard_max_silence_seconds = 10
    monkeypatch.setattr(d, "parse_args", lambda _argv: case.args)
    monkeypatch.setattr(d, "CancellationBarrier", lambda *_args, **_kwargs: case.barrier)
    monkeypatch.setattr(d, "GuardedDocker", lambda _barrier: case.docker)
    monkeypatch.setattr(d, "HTTP", lambda: case.http)

    # First: invalid owner drift on a recreated owner fails closed with exit 75 and empty stdout.
    case.docker.owner_drift = True
    assert d.main([]) == 75
    failed_out = capsys.readouterr()
    assert failed_out.out == ""
    err_record = json.loads(failed_out.err)
    assert err_record["error_code"] == d.a.FAILURE_CODE
    assert err_record["exit_code"] == 75
    assert err_record["failure_kind"] == "contract"
    assert err_record["failure_stage"] == "restore"
    assert err_record["failure_location"].startswith("dev_release_artifact_driver.py:")

    # Second: valid intended owner transition to sealed baseline images publishes complete readback.
    case.docker.owner_drift = False
    _drifted_candidate(case)
    assert d.main([]) == 0
    ok_out = capsys.readouterr()
    assert ok_out.err == ""
    readback = json.loads(ok_out.out)
    evidence = {
        "baseline": captured["manifest"],
        "identity": captured["manifest"]["identity"],
        "exports": {
            comp.ENV_PREFIX + "OPERATION": "restore",
            comp.ENV_PREFIX + "SCOPE": "stack",
            comp.ENV_PREFIX + "MANIFEST_SHA256": captured["manifest_sha256"],
        },
    }
    assert comp.validate_readback(readback, evidence, "restore") == readback


def _attach_real_source_codec(case, tmp_path, *, frozen_bee=False):
    from services.source_ingestion.requirement_state import market_snapshot_writer_samples
    case.docker.source_scratch = SimpleNamespace(name=str(tmp_path))
    case.docker.source_journal = tmp_path / "journal.jsonl"
    case.docker.source_journal.write_text(market_snapshot_writer_samples()["official_daily"])
    case.docker.source_row = {"container_id": "9" * 64, "image_id": "sha256:" + "8" * 64}
    case.docker.source_codecs = {}
    if frozen_bee:
        case.docker.source_codecs[case.docker.source_row["image_id"]] = "bee62bc2978618539984aff9db136b064adc14a0"
    candidate = "sha256:" + "7" * 64
    for image in (candidate, case.docker.source_row["image_id"]):
        case.docker.images[image] = {"id": image, "revision": None, "repo_digests": None}
    case.docker.tags = {"pantheon-source-ingest": candidate}


def test_guarded_seal_rejects_writer_before_any_owner_or_data_mutation(case, tmp_path):
    _attach_real_source_codec(case, tmp_path, frozen_bee=True)
    captured = seal(case, admit_candidate=False)
    before = case.docker.source_journal.read_bytes()
    owners = copy.deepcopy(case.docker.owners)
    containers = copy.deepcopy(case.docker.containers)
    case.docker.calls.clear()
    with pytest.raises(d.a.SourceCompatibilityError):
        admit(case)
    assert case.docker.source_journal.read_bytes() == before
    assert case.docker.owners == owners and case.docker.containers == containers
    assert not (Path(captured["manifest_path"]).parent / "candidate-images.json").exists()
    assert not any(c[0] in ("stop", "start") or (c[0] == "compose" and "up" in c) for c in case.docker.calls)


def test_guarded_seal_qualifies_real_source_codec_at_candidate_blob(case, tmp_path):
    _attach_real_source_codec(case, tmp_path)
    before = case.docker.source_journal.read_bytes()
    seal(case, admit_candidate=False)
    admit(case)
    assert case.args.candidate_image_manifest.exists()
    assert case.docker.source_journal.read_bytes() == before
    assert any(c[0] == "run" and c[-2] == "journal" for c in case.docker.calls)


def test_guarded_seal_rejects_wrong_candidate_source_blob(case, tmp_path):
    _attach_real_source_codec(case, tmp_path)
    seal(case, admit_candidate=False)
    # The immutable writer image is actual 70a, not the candidate's codec blob.
    candidate = case.docker.tags["pantheon-source-ingest"]
    case.docker.source_codecs[candidate] = "70a5bb860e855beacd14445c29bff64ccfa7e8f2"
    with pytest.raises(d.a.StackError, match="not the admitted candidate source"):
        admit(case)


def test_bff_only_candidate_does_not_rebind_unchanged_source_to_bff_sha(case, tmp_path):
    _attach_real_source_codec(case, tmp_path, frozen_bee=True)
    case.docker.tags["pantheon-source-ingest"] = case.docker.source_row["image_id"]
    # Its actual Bee codec intentionally differs from the BFF candidate blob;
    # no Source writer image is changing in this build.
    captured = seal(case, admit_candidate=False)
    before = case.docker.source_journal.read_bytes()
    admit(case)
    assert case.args.candidate_image_manifest.exists()
    assert case.docker.source_journal.read_bytes() == before
    assert captured["manifest"]["stack_baseline"]["services"]["source-ingest"]["source_snapshot"]["journal_sha256"] == hashlib.sha256(before).hexdigest()


@pytest.mark.parametrize("reason", ["lock_wait_timeout", "line_too_long", "probe_timeout", "probe_killed", "probe_no_output"])
def test_driver_forwards_distinct_source_probe_reason_without_text(case, monkeypatch, capsys, reason):
    def refused(*_args, **_kwargs):
        raise d.a.SourceCompatibilityError(reason, None)
    case.args.guard_channel_fd = 9
    case.args.guard_max_silence_seconds = 10
    monkeypatch.setattr(d, "parse_args", lambda _argv: case.args)
    monkeypatch.setattr(d, "CancellationBarrier", lambda *_args, **_kwargs: case.barrier)
    monkeypatch.setattr(d, "GuardedDocker", lambda _barrier: case.docker)
    monkeypatch.setattr(d, "HTTP", lambda: case.http)
    monkeypatch.setattr(d, "run", refused)
    case.args.command = "restore"
    d.main([])
    record = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert record["source_compatibility"] == {"reason": reason, "line": None}
    assert primitive.remote_failure_record(json.dumps(record).encode()) == record


class DeadlineChild:
    def __init__(self, *, code=None, stderr=''):
        self.returncode = code
        self.stderr = stderr
        self.terminated = self.killed = False

    def __enter__(self): return self
    def __exit__(self, *args): pass
    def poll(self): return self.returncode
    def terminate(self):
        self.terminated = True
        self.returncode = -15
    def kill(self):
        self.killed = True
        self.returncode = -9
    def communicate(self, **kwargs):
        if self.returncode is None:
            raise subprocess.TimeoutExpired(['fake-docker'], .1)
        return '', self.stderr


@pytest.mark.parametrize('args,seconds,operation,names', [
    (('image', 'inspect', IDS[0]), 640, 'image inspect', []),
    (('image', 'load', '--input', '/private/archive.tar'), 640, 'image load', []),
    (('compose', '-f', '/private/secret.yml', 'config', '--images', 'source-ingest'),
     640, 'compose config', ['source-ingest']),
    (('stop', 'private-container'), 640, 'stop', []),
    (('start', 'private-container'), 640, 'start', []),
    (('tag', IDS[0], 'pantheon-operator-bff'), 640, 'tag', []),
    (('compose', '-p', 'pantheon', '-f', '/private/secret.yml', 'up', '-d', '--pull', 'never',
      '--wait', '--wait-timeout', '120', *d.a.SERVICES), 640, 'compose up', sorted(d.a.SERVICES)),
    (('compose', '-f', '/private/secret.yml', 'up', '-d', 'source-ingest', 'registry'),
     900, 'compose up', ['registry', 'source-ingest']),
])
def test_guarded_docker_timeout_names_call_and_keeps_other_deadlines(monkeypatch, capsys, args, seconds, operation, names):
    child = DeadlineChild()
    current = [0]
    monkeypatch.setattr(d.time, 'monotonic', lambda: current[0])
    def communicate(**kwargs):
        if child.returncode is not None:
            return '', ''
        current[0] += 301 if operation != 'compose up' else seconds + 1
        raise subprocess.TimeoutExpired(['fake-docker'], .1)
    monkeypatch.setattr(child, 'communicate', communicate)
    monkeypatch.setattr(d.subprocess, 'Popen', lambda *args, **kwargs: child)
    with pytest.raises(d.a.DockerOperationError) as caught:
        d.GuardedDocker(Barrier()).call(*args, timeout_seconds=seconds)
    record = d.a.failure_record(caught.value, 'restore')
    assert record['docker_call'] == {
        'operation': operation, 'services': names,
        'elapsed_seconds': 301 if operation != 'compose up' else seconds + 1,
        'deadline_seconds': 300 if operation != 'compose up' else seconds}
    assert record['exit_code'] == 75 and child.terminated
    assert d.a.remote_failure_record(json.dumps(record).encode()) == record
    assert '/private/' not in json.dumps(record) and 'secret.yml' not in json.dumps(record)
    output = capsys.readouterr()
    assert output.out == ''
    if operation == 'compose up':
        assert json.loads(output.err) == {'operation': 'restore-compose-up', 'services': names, 'deadline_seconds': seconds}
    else:
        assert output.err == ''


def test_guarded_docker_exit_diagnostics_preserve_redaction(monkeypatch):
    child = DeadlineChild(code=1, stderr='PANTHEON_TOKEN=hunter2 Bearer abc.def')
    monkeypatch.setattr(d.subprocess, 'Popen', lambda *args, **kwargs: child)
    with pytest.raises(d.a.DockerOperationError) as caught:
        d.GuardedDocker(Barrier()).call('compose', '-f', '/private/secret.yml', 'up', '-d', 'source-ingest')
    record = d.a.failure_record(caught.value, 'restore')
    assert record['exit_code'] == 1
    assert record['docker_call']['operation'] == 'compose up'
    assert record['docker_call']['services'] == ['source-ingest']
    assert record['docker_call']['elapsed_seconds'] >= 0
    assert not any(v in json.dumps(record) for v in ('hunter2', 'abc.def', '/private/secret.yml'))
    assert d.a.remote_failure_record(json.dumps(record).encode()) == record


def test_restore_cas_tracks_partial_replacement_on_failed_compose(case, monkeypatch):
    # Fail after the fake engine has recreated the trio. The next lease check
    # must not reject those expected mutations as pre-replacement drift.
    sealed = seal(case)
    baseline = sealed['manifest']
    candidate = json.loads(case.args.candidate_image_manifest.read_bytes())
    cas = d.RestoreCAS(case.args, baseline, candidate, case.docker, case.http, case.barrier)
    original = case.docker.call
    def fail_after_replacement(*args, **kwargs):
        if args[0] != 'compose' or 'up' not in args:
            return original(*args, **kwargs)
        assert kwargs['timeout_seconds'] == 640
        case.docker.containers[d.a.SERVICES[0]]['image_id'] = case.docker.built[d.a.SERVICES[0]]['image_id']
        raise d.a.DockerOperationError('fixture timeout', args, 641, 640)
    monkeypatch.setattr(case.docker, 'call', fail_after_replacement)
    with pytest.raises(d.a.DockerOperationError):
        cas.call('compose', 'up', '-d', '--force-recreate', *d.a.SERVICES, timeout_seconds=640)
    monkeypatch.setattr(case.docker, 'call', original)
    cas.check()
    assert cas.replaced and cas.recreated_services == set(d.a.SERVICES)
    before = case.barrier.calls
    case.barrier.fail_at = before + 1
    with pytest.raises(d.a.ArtifactError, match='cancellation'):
        cas.check()


def test_guarded_docker_spawn_failure_names_call_without_exception_text(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError('private env secret')
    monkeypatch.setattr(d.subprocess, 'Popen', missing)
    with pytest.raises(d.a.DockerOperationError) as caught:
        d.GuardedDocker(Barrier()).call('image', 'inspect', IDS[0])
    record = d.a.failure_record(caught.value, 'restore')
    assert record['failure_kind'] == 'filesystem'
    assert record['docker_call']['operation'] == 'image inspect'
    assert 'private env secret' not in json.dumps(record)


# --- DEV-ROUNDTRIP-STEADY-READBACK-20261204 --------------------------------

MEM_CID = f"{900:064x}"
MEM_DUP_CID = f"{901:064x}"
STRAY_CID = f"{902:064x}"
MEM_BASE_IMG = "sha256:" + "a1" * 32
MEM_CAND_IMG = "sha256:" + "b2" * 32
STRAY_IMG = "sha256:" + "e5" * 32


def _attach_steady_memory(case):
    """Attach a non-sealed steady `memory` service to the isolated driver Docker model."""
    docker = case.docker
    docker.memory = {
        "container_id": MEM_CID,
        "image_id": MEM_BASE_IMG,
        "status": "running",
        "health": "healthy",
        "present": True,
        "duplicate": False,
        "stray_present": False,
        "on_compose_up": None,
    }
    docker.memory_health_reads = 0
    docker.declared_extra = ("memory",)
    docker.images[MEM_BASE_IMG] = {"id": MEM_BASE_IMG, "revision": case.args.previous_backend_sha, "repo_digests": None}
    docker.images[MEM_CAND_IMG] = {"id": MEM_CAND_IMG, "revision": case.args.candidate_backend_sha, "repo_digests": None}
    docker.images[STRAY_IMG] = {"id": STRAY_IMG, "revision": case.args.candidate_backend_sha, "repo_digests": None}
    original_call = docker.call

    def wrapped_call(*args, **kwargs):
        if args[0] == "ps" and len(args) == 5:
            out = original_call(*args, **kwargs)
            if docker.memory["present"]:
                out += MEM_CID + "\n"
                if docker.memory["duplicate"]:
                    out += MEM_DUP_CID + "\n"
            if docker.memory["stray_present"]:
                out += STRAY_CID + "\n"
            return out
        if args[0] == "inspect" and args[-1] in (MEM_CID, MEM_DUP_CID):
            docker.calls.append(args)
            if args[2] == d.a.STACK_FORMAT:
                docker.memory_health_reads += 1
                return json.dumps({
                    "service": "memory",
                    "oneoff": "False",
                    "image_id": docker.memory["image_id"],
                    "status": docker.memory["status"],
                    "exit_code": 0 if docker.memory["status"] == "running" else 137,
                    "health_test": ["CMD", "true"],
                    "health": docker.memory["health"],
                })
            if args[2] == d.a.ENV_FORMAT:
                rev = docker.images.get(docker.memory["image_id"], {}).get("revision", case.args.previous_backend_sha)
                return json.dumps(["GIT_SHA=" + rev])
        if args[0] == "inspect" and args[-1] == STRAY_CID:
            docker.calls.append(args)
            if args[2] == d.a.STACK_FORMAT:
                return json.dumps({
                    "service": "stray-svc",
                    "oneoff": "False",
                    "image_id": STRAY_IMG,
                    "status": "running",
                    "exit_code": 0,
                    "health_test": ["CMD", "true"],
                    "health": "healthy",
                })
            if args[2] == d.a.ENV_FORMAT:
                return "[]"
        res = original_call(*args, **kwargs)
        if args[0] == "compose" and "up" in args and docker.memory["on_compose_up"] is not None:
            hook = docker.memory["on_compose_up"]
            docker.memory["on_compose_up"] = None
            hook(docker.memory)
        return res

    docker.call = wrapped_call
    return docker


def _prepare_roundtrip_with_memory(case, *, verify_final=True):
    from scripts import dev_artifact_compensation_evidence as comp

    _attach_steady_memory(case)
    captured = seal(case)
    # Candidate root deploy upgrades the 3 sealed services, protected owners, and steady memory.
    deploy_candidate_frontend(case)
    _drifted_candidate(case)
    case.docker.memory["image_id"] = MEM_CAND_IMG
    verify_res = None
    if verify_final:
        case.docker.memory_health_reads = 0
        case.args.compose_file = case.docker.candidate_compose
        case.args.target = "final"
        case.args.scope = "images"  # opt-in: seals the verified steady expectation
        case.args.roundtrip_steady = True
        verify_res = execute(case, "verify")
        case.args.scope = "auto"
        case.args.roundtrip_steady = False
    return captured, verify_res, comp


@pytest.mark.parametrize("health", ["healthy", "unhealthy"])
def test_ordinary_final_verify_roundtrip_off_leaves_steady_stack_untouched(case, health):
    """Ordinary roundtrip-off verify/final must match frozen base: 0 memory reads, no stack file."""
    captured, _verify_res, _comp = _prepare_roundtrip_with_memory(case, verify_final=False)
    folder = Path(captured["manifest_path"]).parent
    case.docker.memory["health"] = health
    case.docker.calls.clear()
    case.docker.memory_health_reads = 0

    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    verify_res = execute(case, "verify")

    assert verify_res["image_readback_verified"] is True
    assert "stack" not in verify_res
    assert case.docker.memory_health_reads == 0
    assert (folder / "candidate-frontend.json").is_file()
    assert not (folder / d.ROUNDTRIP_CANDIDATE_STACK).exists()
    assert not (folder / "candidate-stack.json").exists()


def test_roundtrip_healthy_control_verifies_every_steady_service_on_both_legs(case):
    captured, verify_res, comp = _prepare_roundtrip_with_memory(case, verify_final=True)
    folder = Path(captured["manifest_path"]).parent
    stack_seal = folder / d.ROUNDTRIP_CANDIDATE_STACK
    # The opt-in (scope images) final verify reads steady services and seals the verified candidate expectation.
    assert case.docker.memory_health_reads >= 1
    assert stack_seal.is_file()

    # Baseline component-only leg: recreates only the 3 sealed services, verifies all steady services.
    case.docker.calls.clear()
    case.docker.memory_health_reads = 0
    case.args.fe_live_link.unlink(missing_ok=True)
    case.args.fe_live_link.symlink_to(case.release)
    case.http.manifest = case.release / "deployment.json"
    case.args.compose_file = case.baseline_compose
    case.args.target = "baseline"
    case.args.scope = "images"
    case.args.roundtrip_steady = True
    baseline_res = execute(case, "restore")
    assert baseline_res["image_readback_verified"] is True
    assert "stack" not in baseline_res
    assert case.docker.memory_health_reads >= 1
    up_calls = [c for c in case.docker.calls if c[0] == "compose" and "up" in c]
    assert len(up_calls) == 1 and up_calls[0][-3:] == d.a.SERVICES
    assert not any(c[0] in ("stop", "start") for c in case.docker.calls)
    assert stack_seal.is_file()
    sealed_stack = json.loads(stack_seal.read_bytes())
    assert sealed_stack["services"]["memory"]["image_id"] == MEM_CAND_IMG
    assert sealed_stack["services"]["memory"]["healthy_at_capture"] is True
    baseline_evidence = {
        "baseline": captured["manifest"],
        "identity": captured["manifest"]["identity"],
        "target": "baseline",
        "exports": {
            comp.ENV_PREFIX + "OPERATION": "restore",
            comp.ENV_PREFIX + "SCOPE": "images",
            comp.ENV_PREFIX + "TARGET": "baseline",
            comp.ENV_PREFIX + "MANIFEST_SHA256": captured["manifest_sha256"],
        },
    }
    assert comp.validate_readback(baseline_res, baseline_evidence, "restore") == baseline_res

    # Same-final return leg: recreates only the 3 sealed services back to candidate, verifies all steady services.
    case.docker.calls.clear()
    case.docker.memory_health_reads = 0
    deploy_candidate_frontend(case)
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    case.args.scope = "auto"
    case.args.roundtrip_steady = False
    case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]
    case.args.fe_target = verify_res["frontend"]["target"]
    final_res = execute(case, "restore-final")
    assert final_res["image_readback_verified"] is True
    assert "stack" not in final_res
    assert case.docker.memory_health_reads >= 1
    up_calls = [c for c in case.docker.calls if c[0] == "compose" and "up" in c]
    assert len(up_calls) == 1 and up_calls[0][-3:] == d.a.SERVICES
    assert not any(c[0] in ("stop", "start") for c in case.docker.calls)
    candidate_receipt = {
        "candidate_image_manifest": json.loads(case.args.candidate_image_manifest.read_bytes()),
    }
    final_evidence = {
        "baseline": captured["manifest"],
        "candidate": candidate_receipt,
        "fe_seal": verify_res["frontend"],
        "identity": captured["manifest"]["identity"],
        "target": "final",
        "exports": {
            comp.ENV_PREFIX + "OPERATION": "restore-final",
            comp.ENV_PREFIX + "SCOPE": "images",
            comp.ENV_PREFIX + "TARGET": "final",
            comp.ENV_PREFIX + "MANIFEST_SHA256": captured["manifest_sha256"],
        },
    }
    assert comp.validate_readback(final_res, final_evidence, "restore-final") == final_res


@pytest.mark.parametrize(
    "fault,expected_service",
    [
        ("unhealthy", "memory"),
        ("missing", "memory"),
        ("stopped", "memory"),
        ("wrong_image_during_leg", "memory"),
        ("ambiguous", "memory"),
        ("stray_service", "stray-svc"),
    ],
)
def test_roundtrip_baseline_leg_rejects_faulty_nonsealed_steady_service_and_names_it(
    case, monkeypatch, capsys, fault, expected_service
):
    captured, _verify_res, _comp = _prepare_roundtrip_with_memory(case, verify_final=True)
    folder = Path(captured["manifest_path"]).parent
    # Fault happens after the last pre-drill check (or during the component-only leg).
    if fault == "unhealthy":
        case.docker.memory["health"] = "unhealthy"
    elif fault == "missing":
        case.docker.memory["present"] = False
    elif fault == "stopped":
        case.docker.memory["status"] = "exited"
    elif fault == "wrong_image_during_leg":
        case.docker.memory["on_compose_up"] = lambda m: m.__setitem__("image_id", MEM_BASE_IMG)
    elif fault == "ambiguous":
        case.docker.memory["duplicate"] = True
    elif fault == "stray_service":
        case.docker.memory["on_compose_up"] = lambda m: m.__setitem__("stray_present", True)

    case.args.fe_live_link.unlink(missing_ok=True)
    case.args.fe_live_link.symlink_to(case.release)
    case.http.manifest = case.release / "deployment.json"
    case.args.compose_file = case.baseline_compose
    case.args.command = "restore"
    case.args.target = "baseline"
    case.args.scope = "images"
    case.args.roundtrip_steady = True
    case.args.guard_channel_fd = 9
    case.args.guard_max_silence_seconds = 10
    monkeypatch.setattr(d, "parse_args", lambda _argv: case.args)
    monkeypatch.setattr(d, "CancellationBarrier", lambda *_args, **_kwargs: case.barrier)
    monkeypatch.setattr(d, "GuardedDocker", lambda _barrier: case.docker)
    monkeypatch.setattr(d, "HTTP", lambda: case.http)

    case.docker.calls.clear()
    case.docker.memory_health_reads = 0
    assert d.main([]) == 75
    output = capsys.readouterr()
    assert output.out == d.MIXED_MARKER + json.dumps({"kind": "mixed", "services": [expected_service]}, sort_keys=True) + "\n"
    record = json.loads(output.err.strip().splitlines()[-1])
    assert record["services"] == [expected_service]
    assert record["failure_stage"] == "restore"
    assert d.a.remote_failure_record(json.dumps(record).encode()) == record
    if fault != "missing":
        assert case.docker.memory_health_reads >= 1
    up_calls = [c for c in case.docker.calls if c[0] == "compose" and "up" in c]
    assert len(up_calls) == 1 and up_calls[0][-3:] == d.a.SERVICES


@pytest.mark.parametrize(
    "fault,expected_service,run_baseline_leg",
    [
        ("unhealthy", "memory", True),
        ("unhealthy_standalone", "memory", False),
        ("missing", "memory", True),
        ("stopped", "memory", True),
        ("wrong_image", "memory", True),
        ("ambiguous", "memory", True),
        ("stray_service", "stray-svc", True),
    ],
)
def test_roundtrip_final_leg_rejects_faulty_nonsealed_steady_service_and_names_it(
    case, monkeypatch, capsys, fault, expected_service, run_baseline_leg
):
    _captured, verify_res, _comp = _prepare_roundtrip_with_memory(case, verify_final=True)
    if run_baseline_leg:
        # Healthy baseline component-only leg succeeds first and seals the candidate steady expectation.
        case.args.fe_live_link.unlink(missing_ok=True)
        case.args.fe_live_link.symlink_to(case.release)
        case.http.manifest = case.release / "deployment.json"
        case.args.compose_file = case.baseline_compose
        case.args.target = "baseline"
        case.args.scope = "images"
        case.args.roundtrip_steady = True
        assert execute(case, "restore")["image_readback_verified"] is True

    # Fault develops before/during same-final return.
    if fault in ("unhealthy", "unhealthy_standalone"):
        case.docker.memory["health"] = "unhealthy"
    elif fault == "missing":
        case.docker.memory["present"] = False
    elif fault == "stopped":
        case.docker.memory["status"] = "exited"
    elif fault == "wrong_image":
        case.docker.memory["image_id"] = MEM_BASE_IMG
    elif fault == "ambiguous":
        case.docker.memory["duplicate"] = True
    elif fault == "stray_service":
        case.docker.memory["stray_present"] = True

    deploy_candidate_frontend(case)
    case.args.compose_file = case.docker.candidate_compose
    case.args.command = "restore-final"
    case.args.target = "final"
    case.args.scope = "auto"
    case.args.roundtrip_steady = False
    case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]
    case.args.fe_target = verify_res["frontend"]["target"]
    case.args.guard_channel_fd = 9
    case.args.guard_max_silence_seconds = 10
    monkeypatch.setattr(d, "parse_args", lambda _argv: case.args)
    monkeypatch.setattr(d, "CancellationBarrier", lambda *_args, **_kwargs: case.barrier)
    monkeypatch.setattr(d, "GuardedDocker", lambda _barrier: case.docker)
    monkeypatch.setattr(d, "HTTP", lambda: case.http)

    case.docker.calls.clear()
    case.docker.memory_health_reads = 0
    assert d.main([]) == 75
    output = capsys.readouterr()
    assert output.out == d.MIXED_MARKER + json.dumps({"kind": "mixed", "services": [expected_service]}, sort_keys=True) + "\n"
    record = json.loads(output.err.strip().splitlines()[-1])
    assert record["services"] == [expected_service]
    assert record["failure_stage"] == "restore-final"
    assert d.a.remote_failure_record(json.dumps(record).encode()) == record
    if fault != "missing":
        assert case.docker.memory_health_reads >= 1
    up_calls = [c for c in case.docker.calls if c[0] == "compose" and "up" in c]
    assert len(up_calls) == 1 and up_calls[0][-3:] == d.a.SERVICES


def test_roundtrip_steady_seal_rejects_symlink_and_omitted_baseline_service(case):
    captured, verify_res, _comp = _prepare_roundtrip_with_memory(case, verify_final=True)
    folder = Path(captured["manifest_path"]).parent
    stack_seal = folder / d.ROUNDTRIP_CANDIDATE_STACK

    # Healthy baseline leg seals the verified candidate stack.
    case.args.fe_live_link.unlink(missing_ok=True)
    case.args.fe_live_link.symlink_to(case.release)
    case.http.manifest = case.release / "deployment.json"
    case.args.compose_file = case.baseline_compose
    case.args.target = "baseline"
    case.args.scope = "images"
    case.args.roundtrip_steady = True
    assert execute(case, "restore")["image_readback_verified"] is True

    # Tampering the seal to omit a baseline steady service fails closed on restore-final.
    tampered = json.loads(stack_seal.read_bytes())
    del tampered["services"]["memory"]
    stack_seal.unlink()
    d._publish(stack_seal, d.a.manifest_bytes(tampered))

    deploy_candidate_frontend(case)
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    case.args.scope = "auto"
    case.args.roundtrip_steady = False
    case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]
    case.args.fe_target = verify_res["frontend"]["target"]
    with pytest.raises(d.a.ArtifactError, match="omits baseline steady services"):
        execute(case, "restore-final")

    # Replacing the seal with a symlink also fails closed.
    decoy = folder / "decoy.json"
    decoy.write_bytes(b"{}")
    stack_seal.unlink()
    stack_seal.symlink_to(decoy)
    with pytest.raises(d.a.ArtifactError):
        execute(case, "restore-final")


@pytest.mark.parametrize("leg", ["baseline", "final"])
def test_roundtrip_steady_readback_names_sealed_service_degrading_after_image_check(case, monkeypatch, leg):
    _captured, verify_res, _comp = _prepare_roundtrip_with_memory(case, verify_final=True)
    if leg == "final":
        case.args.fe_live_link.unlink(missing_ok=True)
        case.args.fe_live_link.symlink_to(case.release)
        case.http.manifest = case.release / "deployment.json"
        case.args.compose_file = case.baseline_compose
        case.args.target = "baseline"
        case.args.scope = "images"
        case.args.roundtrip_steady = True
        assert execute(case, "restore")["image_readback_verified"] is True

    orig_validate_owners = d._validate_owners

    def degrade_sealed_after_owners(*args, **kwargs):
        orig_validate_owners(*args, **kwargs)
        case.docker.containers["agora-interaction-worker"]["health"] = "unhealthy"

    monkeypatch.setattr(d, "_validate_owners", degrade_sealed_after_owners)
    if leg == "baseline":
        case.args.fe_live_link.unlink(missing_ok=True)
        case.args.fe_live_link.symlink_to(case.release)
        case.http.manifest = case.release / "deployment.json"
        case.args.compose_file = case.baseline_compose
        case.args.target = "baseline"
        case.args.scope = "images"
        case.args.roundtrip_steady = True
        cmd = "restore"
    else:
        deploy_candidate_frontend(case)
        case.args.compose_file = case.docker.candidate_compose
        case.args.target = "final"
        case.args.scope = "auto"
        case.args.roundtrip_steady = False
        case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
        case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]
        case.args.fe_target = verify_res["frontend"]["target"]
        cmd = "restore-final"
    with pytest.raises(d.a.StackMixedError) as caught:
        execute(case, cmd)
    assert caught.value.services == ("agora-interaction-worker",)


def _baseline_leg(case):
    case.args.fe_live_link.unlink(missing_ok=True)
    case.args.fe_live_link.symlink_to(case.release)
    case.http.manifest = case.release / "deployment.json"
    case.args.compose_file = case.baseline_compose
    case.args.target = "baseline"
    case.args.scope = "images"
    case.args.roundtrip_steady = True
    return execute(case, "restore")


def test_roundtrip_pre_leg_wrong_image_drift_is_rejected_on_both_legs(case):
    _captured, verify_res, _comp = _prepare_roundtrip_with_memory(case, verify_final=True)
    case.docker.memory["image_id"] = MEM_BASE_IMG  # drift after the verified candidate
    with pytest.raises(d.a.StackMixedError) as caught:
        _baseline_leg(case)
    assert caught.value.services == ("memory",)
    case.docker.memory["image_id"] = MEM_CAND_IMG
    assert _baseline_leg(case)["image_readback_verified"] is True
    case.docker.memory["image_id"] = MEM_BASE_IMG
    deploy_candidate_frontend(case)
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    case.args.scope = "auto"
    case.args.roundtrip_steady = False
    case.args.fe_manifest_sha256 = verify_res["frontend"]["manifest_sha256"]
    case.args.fe_dist_sha256 = verify_res["frontend"]["dist_sha256"]
    case.args.fe_target = verify_res["frontend"]["target"]
    with pytest.raises(d.a.StackMixedError) as caught:
        execute(case, "restore-final")
    assert caught.value.services == ("memory",)


def test_roundtrip_unhealthy_steady_service_at_capture_cannot_seal_or_pass(case):
    _attach_steady_memory(case)
    case.docker.memory["health"] = "unhealthy"
    seal(case)
    deploy_candidate_frontend(case)
    _drifted_candidate(case)
    case.docker.memory["image_id"] = MEM_CAND_IMG
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    case.args.scope = "images"
    case.args.roundtrip_steady = True
    with pytest.raises(d.a.StackMixedError) as caught:
        execute(case, "verify")
    assert caught.value.services == ("memory",)


def test_roundtrip_leg_requires_verify_seal(case):
    _prepare_roundtrip_with_memory(case, verify_final=False)
    with pytest.raises(d.a.ArtifactError, match="steady seal is missing"):
        _baseline_leg(case)


MINIO_CID = f"{903:064x}"
MINIO_IMG = "sha256:" + "f6" * 32


def _attach_retired(case):
    """A running legacy container the exact Compose no longer declares (retired MinIO residue)."""
    docker = case.docker
    state = {"present": True}
    docker.images[MINIO_IMG] = {"id": MINIO_IMG, "revision": case.args.previous_backend_sha, "repo_digests": None}
    original_call = docker.call

    def wrapped(*args, **kwargs):
        if args[0] == "ps" and len(args) == 5:
            return original_call(*args, **kwargs) + (MINIO_CID + "\n" if state["present"] else "")
        if args[0] == "inspect" and args[-1] == MINIO_CID:
            docker.calls.append(args)
            if args[2] == d.a.STACK_FORMAT:
                return json.dumps({"service": "minio", "oneoff": "False", "image_id": MINIO_IMG, "status": "running",
                                   "exit_code": 0, "health_test": ["NONE"], "health": ""})
            if args[2] == d.a.ENV_FORMAT:
                return "[]"
        return original_call(*args, **kwargs)

    docker.call = wrapped
    return state


def test_roundtrip_retired_undeclared_container_is_outside_steady_scope(case):
    """A baseline-running service the exact Compose no longer declares is neither required nor drift."""
    _attach_steady_memory(case)
    legacy = _attach_retired(case)
    captured = seal(case)
    deploy_candidate_frontend(case)
    _drifted_candidate(case)
    case.docker.memory["image_id"] = MEM_CAND_IMG
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    case.args.scope = "images"
    case.args.roundtrip_steady = True
    assert execute(case, "verify")["image_readback_verified"] is True
    assert "minio" not in json.loads((Path(captured["manifest_path"]).parent / d.ROUNDTRIP_CANDIDATE_STACK).read_bytes())["services"]
    assert _baseline_leg(case)["image_readback_verified"] is True
    legacy["present"] = False  # absence of retired residue is also fine
    assert legacy["present"] is False


def test_roundtrip_baseline_leg_accepts_service_retired_by_candidate_compose(case):
    """Declared+running in baseline Compose, retired by candidate Compose: absent from seal, not a failure."""
    _attach_steady_memory(case)
    legacy = _attach_retired(case)
    case.docker.declared_extra = ("minio",)
    captured = seal(case)
    deploy_candidate_frontend(case)
    _drifted_candidate(case)
    case.docker.memory["image_id"] = MEM_CAND_IMG
    original = case.docker.call

    def candidate_without_minio(*args, **kwargs):
        out = original(*args, **kwargs)
        if args[0] == "compose" and "config" in args and "--images" not in args and "--env-file" not in args \
                and Path(args[args.index("-f") + 1]) == case.docker.candidate_compose:
            model = json.loads(out)
            model["services"].pop("minio", None)
            return json.dumps(model)
        return out

    case.docker.call = candidate_without_minio
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    case.args.scope = "images"
    case.args.roundtrip_steady = True
    assert execute(case, "verify")["image_readback_verified"] is True
    seal_bytes = json.loads((Path(captured["manifest_path"]).parent / d.ROUNDTRIP_CANDIDATE_STACK).read_bytes())
    assert "minio" not in seal_bytes["services"]
    legacy["present"] = False  # the candidate deploy removed the retired container
    assert _baseline_leg(case)["image_readback_verified"] is True


def test_ordinary_release_scope_images_without_roundtrip_flag_never_reads_or_seals(case):
    """prepare() rewrites auto to images for every final verify; only --roundtrip-steady may seal."""
    captured, _v, _c = _prepare_roundtrip_with_memory(case, verify_final=False)
    folder = Path(captured["manifest_path"]).parent
    case.docker.memory["health"] = "unhealthy"
    case.docker.memory_health_reads = 0
    case.args.compose_file = case.docker.candidate_compose
    case.args.target = "final"
    case.args.scope = "images"
    case.args.roundtrip_steady = False
    assert execute(case, "verify")["image_readback_verified"] is True
    assert case.docker.memory_health_reads == 0
    assert not (folder / d.ROUNDTRIP_CANDIDATE_STACK).exists()


def test_reproduces_root_48282927391_public_bff_mismatch_then_passes_with_served_baseline(case):
    """Reproduce Root 48282927391: hosted BFF serves 9e2fdd15d (from deployed_not_accepted
    Root 48203338889) while FE deployment.json keeps bffCommit e0ac8851c."""
    manifest_backend_sha = "e0ac8851c561b0d3c5cc304ce6ae8296af19dfc8"
    served_bff_sha = case.args.previous_backend_sha  # git commit backing baseline compose & running images
    fe_sha = "0568a17c4b2a23deef8da1df801a819bca151c0f"

    # Point the live FE deployment.json at the unchanged accepted FE pair (bffCommit = e0ac8851c).
    manifest_path = case.release / "deployment.json"
    manifest_path.write_text(json.dumps({
        "schemaVersion": 1,
        "repository": "ajoe734/execute-plans",
        "app": "execute-plans",
        "sourceBranch": "dev",
        "bffCommitEvidence": True,
        "deploymentState": "accepted",
        "frontendSha": fe_sha,
        "commit": fe_sha,
        "frontend": {"repository": "ajoe734/execute-plans", "commitSha": fe_sha},
        "bffCommit": manifest_backend_sha,
        "bffSourceCommitSha": manifest_backend_sha,
        "bff": {"baseUrl": "https://api.dev.mvl-cap.tw", "sourceCommitSha": manifest_backend_sha, "sourceCommitKnown": True},
        "artifactDigestSha256": d.a.frontend_dist_digest(case.release),
    }))
    case.args.previous_frontend_sha = fe_sha

    # 1. Exact reproduction of Root 48282927391: before the fix, rollback_baseline
    # passed the FE manifest backend (e0ac8851c) as previous_backend_sha while
    # /bff/version served 9e2fdd15d, failing at dev_release_artifact_driver.py _public.
    case.http.source = "9e2fdd15d6f3f4814dba8f7881a28f2d0c812c3c"
    fe_only = d.a.capture_frontend(
        release_store=case.args.fe_release_store,
        live_link=case.args.fe_live_link,
        frontend_sha=fe_sha,
        backend_sha=manifest_backend_sha,
    )
    old_args = SimpleNamespace(**vars(case.args))
    old_args.previous_backend_sha = manifest_backend_sha
    with pytest.raises(d.a.ArtifactError, match="public BFF source readback mismatch"):
        d._public(old_args, fe_only, case.http, case.barrier)
    assert not list(d.ROOT.rglob("manifest.json"))

    # 2. Without previous_fe_manifest_backend_sha, using served_bff_sha as
    # previous_backend_sha fails FE capture against the unchanged deployment.json.
    case.http.source = served_bff_sha
    with pytest.raises(d.a.ArtifactError, match="FE manifest source pair mismatch"):
        execute(case)
    assert not list(d.ROOT.rglob("manifest.json"))

    # 3. With the split baseline (previous_backend_sha = served BFF,
    # previous_fe_manifest_backend_sha = FE manifest bffCommit), capture ->
    # seal-candidate -> verify -> restore all pass cleanly without forging FE bytes.
    case.args.previous_fe_manifest_backend_sha = manifest_backend_sha
    captured = seal(case)
    assert captured["manifest"]["identity"]["previous_backend_sha"] == served_bff_sha
    assert captured["manifest"]["image_bundle"]["source_sha"] == served_bff_sha
    assert captured["manifest"]["frontend"]["backend_sha"] == manifest_backend_sha
    assert captured["manifest"]["frontend"]["frontend_sha"] == fe_sha

    verified = execute(case, "verify")
    assert verified["public"]["source_sha"] == served_bff_sha
    assert verified["frontend"]["backend_sha"] == manifest_backend_sha

    # Simulate candidate rollout then rollback to the served baseline.
    for service, row in case.docker.built.items():
        case.docker.containers[service]["image_id"] = row["image_id"]
    case.http.source = case.args.candidate_backend_sha
    restored = execute(case, "restore")
    assert restored["image_readback_verified"] is True
    assert restored["public"]["source_sha"] == served_bff_sha
    assert restored["frontend"]["backend_sha"] == manifest_backend_sha


def test_previous_fe_manifest_backend_sha_invalid_or_mismatched_fails_closed(case):
    case.args.previous_fe_manifest_backend_sha = "not-a-sha"
    with pytest.raises(d.a.ArtifactError, match="invalid previous_fe_manifest_backend_sha"):
        execute(case)

    case.args.previous_fe_manifest_backend_sha = "1" * 40
    with pytest.raises(d.a.ArtifactError, match="FE manifest source pair mismatch"):
        execute(case)

    # Capture with valid matching baseline, then load with a mismatched FE manifest SHA.
    case.args.previous_fe_manifest_backend_sha = case.args.previous_backend_sha
    seal(case)
    case.args.previous_fe_manifest_backend_sha = "2" * 40
    with pytest.raises(d.a.ArtifactError, match="FE source pair is not the admitted baseline"):
        execute(case, "verify")
