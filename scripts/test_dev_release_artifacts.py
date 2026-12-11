"""Isolated primitive tests; all Docker IDs/archives here are synthetic fixtures."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import pytest

from scripts import dev_release_artifacts as artifacts


SOURCE = "a" * 40
FRONTEND = "b" * 40
IDS = tuple("sha256:" + str(i) * 64 for i in (1, 2, 3))


class FakeDocker:
    def __init__(self):
        self.calls = []
        self.containers = {service: {"image_id": image, "status": "running", "health": "healthy"}
                           for service, image in zip(artifacts.SERVICES, IDS)}
        self.images = {image: {"id": image, "revision": SOURCE, "repo_digests": None} for image in IDS}
        self.fail_save = self.fail_load = self.fail_up = self.drift = False
        self.override = None

    def call(self, *args, **kwargs):
        self.calls.append(args)
        # Whole-stack primitives: project-wide listing, stack rows, env, tag.
        if args[0] == "ps" and len(args) == 5:
            return "".join(f"{index + 1:064x}\n" for index in range(len(artifacts.SERVICES)))
        if args[0] == "inspect" and args[2] == artifacts.STACK_FORMAT:
            service = artifacts.SERVICES[int(args[-1], 16) - 1]
            row = self.containers[service]
            return json.dumps({"service": service, "oneoff": "False", "container_number": "1", "image_id": row["image_id"],
                               "status": row["status"], "exit_code": 0, "health_test": ["CMD", "true"],
                               "health": row["health"]})
        if args[0] == "inspect" and args[2] == artifacts.STACK_ENV_FORMAT:
            return json.dumps("GIT_SHA=" + SOURCE) + "\n"
        if args[0] == "tag":
            self.tags = getattr(self, "tags", {})
            self.tags[args[2]] = args[1]
            return ""
        if args[0] == "ps":
            service = args[-1].rsplit("=", 1)[1]
            index = artifacts.SERVICES.index(service) + 1
            return f"{index:064x}\n"
        if args[0] == "inspect" and int(args[-1], 16) > len(artifacts.SERVICES) and args[2] in (
                artifacts.ISSUER_ENV_FORMAT, artifacts.RESTART_FORMAT):
            # Owner containers (e.g. the existing issuer) outside the sealed set: posture capture only.
            if args[2] == artifacts.RESTART_FORMAT:
                return json.dumps("unless-stopped")
            return "".join(json.dumps(f"{k}={v}") + "\n" for k, v in getattr(self, "issuer_env", {
                "PANTHEON_ENV": "dev", "PANTHEON_DEV_BFF_TENANT_ID": "tenant-dev",
                "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true"}).items())
        if args[0] == "inspect":
            return json.dumps(self.containers[artifacts.SERVICES[int(args[-1], 16) - 1]])
        if args[:2] == ("image", "inspect"):
            ref = getattr(self, "tags", {}).get(args[-1], args[-1])
            if ref not in self.images:
                raise artifacts.ArtifactError("fixture image missing")
            return json.dumps(self.images[ref])
        if args[:2] == ("image", "save"):
            Path(args[3]).write_text(json.dumps(self.images[args[-1]]))
            if self.fail_save:
                raise artifacts.ArtifactError("fixture partial save")
            return ""
        if args[:2] == ("image", "load"):
            if self.fail_load:
                raise artifacts.ArtifactError("fixture load failure")
            row = json.loads(Path(args[-1]).read_text())
            self.images[row["id"]] = row
            return "loaded"
        if args[0] == "compose" and "config" in args:
            # Like the real file, every service is profiled: none renders without a profile.
            if "--profile" not in args:
                return json.dumps({"name": "pantheon"})
            return json.dumps({"services": {name: {"build": {"context": "."}, "image": "pantheon-" + name}
                                            for name in artifacts.SERVICES}})
        if args[0] == "compose":
            if self.fail_up:
                raise artifacts.ArtifactError("fixture recreate failure")
            paths = [args[i + 1] for i, value in enumerate(args) if value == "-f"]
            self.override = json.loads(Path(paths[-1]).read_text())
            for service, row in self.override["services"].items():
                if service in self.containers:
                    self.containers[service]["image_id"] = row["image"]
            if self.drift:
                self.containers[artifacts.SERVICES[0]]["image_id"] = "sha256:" + "9" * 64
            return ""
        raise AssertionError(args)


@pytest.fixture
def image_case(tmp_path):
    root = tmp_path / "archives"
    root.mkdir(mode=0o700)
    docker = FakeDocker()
    checks = []
    lease = lambda: checks.append(True)
    bundle = artifacts.capture_images(docker=docker, archive_root=root, source_sha=SOURCE, check_lease=lease)
    compose = tmp_path / "compose.json"
    compose.write_text(json.dumps({"services": {s: {"build": "."} for s in artifacts.SERVICES}}))
    return root, docker, checks, lease, bundle, compose


def validate(case, bundle=None, **overrides):
    root, _, _, _, original, _ = case
    raw = artifacts.manifest_bytes(bundle if bundle is not None else original)
    params = dict(expected_sha256=hashlib.sha256(raw).hexdigest(), expected_source_sha=SOURCE, archive_root=root)
    params.update(overrides)
    return artifacts.validate_images(raw, **params)


def restore(case, **overrides):
    root, docker, _, lease, bundle, compose = case
    raw = artifacts.manifest_bytes(bundle)
    params = dict(expected_sha256=hashlib.sha256(raw).hexdigest(), expected_source_sha=SOURCE,
                  archive_root=root, compose_files=((compose, hashlib.sha256(compose.read_bytes()).hexdigest()),),
                  docker=docker, check_lease=lease, environment="dev")
    params.update(overrides)
    return artifacts.restore_images(raw, **params)


def test_capture_individual_ids_and_absent_registry_metadata(image_case):
    root, docker, checks, _, bundle, _ = image_case
    assert [bundle["services"][s]["image_id"] for s in artifacts.SERVICES] == list(IDS)
    assert len(bundle["archives"]) == len(list(root.glob("*.tar"))) == 3
    assert all(row["repo_digests"] is None for row in bundle["services"].values())
    assert len(checks) >= 5
    assert "Config.Env" not in str(docker.calls)
    assert validate(image_case) == bundle


def test_third_party_image_without_config_labels_is_inspectable():
    # Opt-in, real Docker regression for the official pgvector image, whose
    # Config.Labels is null. No OCI revision may be invented from source_sha.
    image = os.getenv("PANTHEON_RETRIEVAL_TEST_IMAGE")
    if not image:
        pytest.skip("Set PANTHEON_RETRIEVAL_TEST_IMAGE to an isolated local pgvector image")
    docker = artifacts.Docker()
    image_id = docker.call("image", "inspect", "--format", "{{.Id}}", image).strip()
    row = artifacts._image(docker, image_id)
    assert row["id"] == image_id
    assert row["revision"] is None
    assert row["repo_digests"]


def test_capture_deduplicates_shared_image_without_inventing_revision(tmp_path):
    tmp_path.chmod(0o700)
    docker = FakeDocker()
    for row in docker.containers.values():
        row["image_id"] = IDS[0]
    docker.images[IDS[0]]["revision"] = None
    result = artifacts.capture_images(docker=docker, archive_root=tmp_path, source_sha=SOURCE, check_lease=lambda: None)
    assert len(result["archives"]) == 1
    assert all(row["oci_revision"] is None for row in result["services"].values())
    assert len([call for call in docker.calls if call[:2] == ("image", "save")]) == 1


@pytest.mark.parametrize("change", ["source", "schema", "extra_service", "missing_service", "image_id", "archive_path", "archive_digest", "archive_size", "revision", "repo_digest", "extra_field"])
def test_invalid_manifests_fail_before_restore(image_case, change):
    bundle = copy.deepcopy(image_case[4])
    service = bundle["services"][artifacts.SERVICES[0]]
    archive = bundle["archives"][IDS[0]]
    if change == "source": bundle["source_sha"] = "c" * 40
    elif change == "schema": bundle["schema_version"] = "other"
    elif change == "extra_service": bundle["services"]["governance"] = service
    elif change == "missing_service": bundle["services"].pop(artifacts.SERVICES[0])
    elif change == "image_id": service["image_id"] = "latest"
    elif change == "archive_path": archive["name"] = "../elsewhere"
    elif change == "archive_digest": archive["sha256"] = "c" * 64
    elif change == "archive_size": archive["size"] = True
    elif change == "revision": service["oci_revision"] = "c" * 40
    elif change == "repo_digest": service["repo_digests"] = ["fabricated:latest"]
    elif change == "extra_field": bundle["secret"] = "should-not-be-accepted"
    with pytest.raises(artifacts.ArtifactError):
        validate(image_case, bundle)


def test_trusted_hash_and_duplicate_keys_are_enforced(image_case):
    with pytest.raises(artifacts.ArtifactError, match="trusted digest"):
        validate(image_case, expected_sha256="0" * 64)
    raw = b'{"source_sha":1,"source_sha":2}'
    with pytest.raises(artifacts.ArtifactError, match="duplicate"):
        artifacts.validate_images(raw, expected_sha256=hashlib.sha256(raw).hexdigest(),
                                  expected_source_sha=SOURCE, archive_root=image_case[0])


@pytest.mark.parametrize("mode", ["missing", "tampered", "symlink", "directory"])
def test_unavailable_archive_never_loads_or_recreates(image_case, mode):
    root, docker, _, _, bundle, _ = image_case
    target = root / bundle["archives"][IDS[0]]["name"]
    target.unlink()
    if mode == "tampered": target.write_bytes(b"different")
    elif mode == "symlink": target.symlink_to(root / bundle["archives"][IDS[1]]["name"])
    elif mode == "directory": target.mkdir()
    docker.calls.clear()
    with pytest.raises((artifacts.ArtifactError, OSError)):
        restore(image_case)
    assert not docker.calls


def test_restore_loads_retained_ids_without_build_pull_or_owner_commands(image_case):
    root, docker, checks, _, bundle, _ = image_case
    docker.images.clear()
    for row in docker.containers.values():
        row["image_id"] = "sha256:" + "9" * 64
    docker.calls.clear()
    result = restore(image_case)
    assert result == {"image_readback_verified": True, "services": dict(zip(artifacts.SERVICES, IDS))}
    command = next(call for call in docker.calls if call[0] == "compose" and "up" in call)
    assert command[-3:] == artifacts.SERVICES
    assert "--no-build" in command and "--no-deps" in command
    assert command[command.index("--pull") + 1] == "never"
    assert "--build" not in command and "build" not in command
    assert all(row["pull_policy"] == "never" for row in docker.override["services"].values())
    assert len([c for c in docker.calls if c[:2] == ("image", "load")]) == 3
    assert set(root.iterdir()) == {root / row["name"] for row in bundle["archives"].values()}


def test_restore_health_timeout_preserves_retained_worker_probe(image_case, tmp_path):
    _, docker, _, _, _, compose = image_case
    probe = ["CMD", "python", "scripts/run_agora_interaction_worker.py", "--healthcheck"]
    model = json.loads(compose.read_text())
    model["services"]["agora-interaction-worker"]["healthcheck"] = {
        "test": probe, "timeout": "5s", "interval": "30s", "retries": 3,
    }
    compose.write_text(json.dumps(model))
    restore(image_case)
    override = tmp_path / "readback-override.json"
    override.write_text(json.dumps(docker.override))
    # Use Compose itself to prove that changing the timeout keeps the original
    # probe and failure threshold, rather than disabling or replacing health.
    result = subprocess.run(
        ["docker", "compose", "-f", str(compose), "-f", str(override), "config", "--format", "json"],
        capture_output=True, text=True, check=True,
    )
    health = json.loads(result.stdout)["services"]["agora-interaction-worker"]["healthcheck"]
    assert health["test"] == probe
    assert health["timeout"] == "30s"
    assert health["interval"] == "30s"
    assert health["retries"] == 3
    assert health.get("disable") is not True


@pytest.mark.parametrize("mode", ["lease", "production", "compose", "load", "up", "readback"])
def test_restore_failures_never_emit_success(image_case, mode):
    _, docker, _, _, _, compose = image_case
    overrides = {}
    if mode == "lease":
        def denied(): raise artifacts.ArtifactError("expired lease")
        overrides["check_lease"] = denied
    elif mode == "production": overrides["environment"] = "production"
    elif mode == "compose": overrides["compose_files"] = ((compose, "0" * 64),)
    elif mode == "load": docker.images.clear(); docker.fail_load = True
    elif mode == "up": docker.fail_up = True
    elif mode == "readback": docker.drift = True
    docker.calls.clear()
    with pytest.raises(artifacts.ArtifactError):
        restore(image_case, **overrides)
    if mode in ("lease", "production", "compose"):
        assert not docker.calls


def test_partial_capture_is_not_published(tmp_path):
    tmp_path.chmod(0o700)
    docker = FakeDocker()
    docker.fail_save = True
    with pytest.raises(artifacts.ArtifactError):
        artifacts.capture_images(docker=docker, archive_root=tmp_path, source_sha=SOURCE, check_lease=lambda: None)
    assert not list(tmp_path.iterdir())


def test_capture_still_rejects_stopped_container(tmp_path):
    tmp_path.chmod(0o700)
    docker = FakeDocker()
    docker.containers[artifacts.SERVICES[0]]["status"] = "exited"
    with pytest.raises(artifacts.ArtifactError, match="not running"):
        artifacts.capture_images(docker=docker, archive_root=tmp_path,
                                 source_sha=SOURCE, check_lease=lambda: None)
    assert not any(call[:2] == ("image", "save") for call in docker.calls)


def test_restore_still_rejects_unhealthy_container(image_case):
    image_case[1].containers["loop-run-projector-scheduler"]["health"] = "unhealthy"
    with pytest.raises(artifacts.ArtifactError, match="not running and healthy"):
        restore(image_case)


def test_capture_requires_private_real_storage(tmp_path):
    tmp_path.chmod(0o755)
    with pytest.raises(artifacts.ArtifactError, match="private"):
        artifacts.capture_images(docker=FakeDocker(), archive_root=tmp_path, source_sha=SOURCE, check_lease=lambda: None)


@pytest.fixture
def frontend_case(tmp_path):
    store = tmp_path / "releases"
    store.mkdir()
    release = store / "qualified-release"
    release.mkdir()
    (release / "assets").mkdir()
    (release / "assets" / "app.js").write_text("console.log('fixture');\n")
    (release / "index.html").write_text("<html>synthetic fixture</html>\n")
    digest = artifacts.frontend_dist_digest(release)
    manifest = {"schemaVersion": 1, "repository": "ajoe734/execute-plans", "deploymentState": "accepted",
                "app": "execute-plans", "sourceBranch": "dev", "bffCommitEvidence": True,
                "commit": FRONTEND, "frontendSha": FRONTEND, "bffCommit": SOURCE,
                "bffSourceCommitSha": SOURCE, "artifactDigestSha256": digest}
    (release / "deployment.json").write_text(json.dumps(manifest))
    link = tmp_path / "live"
    link.symlink_to(release)
    return store, release, link


def capture_fe(case):
    store, _, link = case
    return artifacts.capture_frontend(release_store=store, live_link=link, frontend_sha=FRONTEND, backend_sha=SOURCE)


@pytest.mark.parametrize("change", ["assets", "manifest_bytes", "target", "source", "symlink_asset", "symlink_receipt", "outside"])
def test_same_source_does_not_mask_frontend_artifact_drift(frontend_case, change):
    store, release, link = frontend_case
    before = capture_fe(frontend_case)
    if change == "assets": (release / "index.html").write_text("different")
    elif change == "manifest_bytes":
        manifest = release / "deployment.json"
        manifest.write_bytes(manifest.read_bytes() + b"\n")
    elif change == "target":
        other = store / "same-bytes-other-release"
        shutil.copytree(release, other)
        link.unlink(); link.symlink_to(other)
    elif change == "source":
        manifest = release / "deployment.json"
        data = json.loads(manifest.read_text()); data["commit"] = "c" * 40
        manifest.write_text(json.dumps(data))
    elif change == "symlink_asset": (release / "escape.js").symlink_to(release / "index.html")
    elif change == "symlink_receipt": (release / ".prepared-receipt.json").symlink_to(release / "index.html")
    elif change == "outside": link.unlink(); link.symlink_to(store.parent)
    with pytest.raises((artifacts.ArtifactError, OSError)):
        artifacts.verify_frontend(before, release_store=store, live_link=link)


def test_frontend_exact_readback(frontend_case):
    before = capture_fe(frontend_case)
    artifacts.verify_frontend(before, release_store=frontend_case[0], live_link=frontend_case[2])


def test_prepared_receipt_does_not_change_frontend_asset_identity(frontend_case):
    before = capture_fe(frontend_case)
    (frontend_case[1] / ".prepared-receipt.json").write_text('{"fixture": "prepared"}\n')
    assert capture_fe(frontend_case) == before
    artifacts.verify_frontend(before, release_store=frontend_case[0], live_link=frontend_case[2])


@pytest.mark.parametrize("field,value", [("artifactDigest", "0" * 64), ("frontend", {"commitSha": "c" * 40}),
                                         ("bff", {"sourceCommitSha": "c" * 40}), ("sourceBranch", "main"),
                                         ("bffCommitEvidence", False)])
def test_frontend_conflicting_manifest_claims_fail(frontend_case, field, value):
    manifest = frontend_case[1] / "deployment.json"
    data = json.loads(manifest.read_text()); data[field] = value
    manifest.write_text(json.dumps(data))
    with pytest.raises(artifacts.ArtifactError):
        capture_fe(frontend_case)


def test_wrong_image_inside_authenticated_archive_fails_before_compose(image_case):
    root, docker, _, _, bundle, _ = image_case
    archive = bundle["archives"][IDS[0]]
    target = root / archive["name"]
    target.write_text(json.dumps({"id": "sha256:" + "f" * 64, "revision": SOURCE, "repo_digests": None}))
    archive["sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
    archive["size"] = target.stat().st_size
    archive["name"] = IDS[0].removeprefix("sha256:") + "-" + archive["sha256"] + ".tar"
    target.rename(root / archive["name"])
    docker.images.clear(); docker.calls.clear()
    with pytest.raises(artifacts.ArtifactError):
        restore(image_case)
    assert not any(call[0] == "compose" for call in docker.calls)


def test_same_image_can_have_distinct_archive_bytes_without_overwrite(image_case):
    root, docker, _, lease, first, _ = image_case
    for row in docker.images.values():
        row["repo_digests"] = []  # Same immutable image, different optional tag metadata.
    second = artifacts.capture_images(docker=docker, archive_root=root, source_sha=SOURCE, check_lease=lease)
    assert set(first["archives"]) == set(second["archives"])
    assert len(list(root.glob("*.tar"))) == 6
    validate(image_case, first)
    validate(image_case, second)


def test_actual_docker_transport_cannot_use_ambient_remote_context(monkeypatch):
    observed = []
    monkeypatch.setenv("DOCKER_HOST", "tcp://not-approved.invalid:2375")
    monkeypatch.setenv("DOCKER_CONTEXT", "not-approved")
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: observed.append((args, kwargs)) or
                        subprocess.CompletedProcess(args, 0, stdout="fixture"))
    assert artifacts.Docker().call("image", "inspect", IDS[0]) == "fixture"
    args, options = observed[0]
    assert args[:3] == ["docker", "--host", "unix:///var/run/docker.sock"]
    assert "DOCKER_HOST" not in options["env"] and "DOCKER_CONTEXT" not in options["env"]
    assert options["check"] and options.get("shell", False) is False


def test_canonical_dist_matches_separate_frontend_helper(frontend_case):
    """Optional cross-repo parity; point to the real FE file, never copy it here."""
    helper = os.environ.get("PANTHEON_FE_RELEASE_CANDIDATE_HELPER")
    if not helper or shutil.which("node") is None:
        pytest.skip("requires the separately checked-out FE digest helper and Node")
    release = frontend_case[1]
    (release / "é.txt").write_text("utf8 fixture")
    (release / "😀.txt").write_text("astral fixture")
    (release / ".prepared-receipt.json").write_text('{"fixture": "prepared"}\n')
    script = "const m=await import(process.argv[1]); console.log(m.digestReleaseDist({distDir:process.argv[2]}).artifactDigestSha256)"
    result = subprocess.run(["node", "--input-type=module", "-e", script,
                             Path(helper).resolve().as_uri(), str(release)], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == artifacts.frontend_dist_digest(release)


@pytest.mark.parametrize("field", ["failure_stage", "failure_kind", "failure_location", "exit_code"])
@pytest.mark.parametrize("invalid", [None, [], {}, True, "fixture-secret", 0, -1])
def test_malformed_failure_metadata_is_ignored_without_secondary_exception(field, invalid):
    row = artifacts.failure_record(artifacts.ArtifactError("fixture-secret"), "capture")
    row[field] = invalid
    assert artifacts.remote_failure_record(json.dumps(row).encode()) is None


def test_diagnostic_parser_ignores_duplicate_keys_untrusted_fields_and_bounded_noise():
    row = artifacts.failure_record(artifacts.ArtifactError("fixture-secret"), "capture")
    valid = json.dumps(row).encode()
    assert artifacts.remote_failure_record(b"private raw stderr\n" + valid) == row
    assert artifacts.remote_failure_record(b'{"status":"error",' + valid[1:]) is None
    assert artifacts.remote_failure_record(json.dumps({**row, "stderr": "fixture-secret"}).encode()) is None
    assert artifacts.remote_failure_record(b"[" * 2000) is None
    assert artifacts.remote_failure_record(b"x" * (1024 * 1024 + 1)) is None
    assert artifacts.remote_failure_record(b"\xff") is None


@pytest.mark.parametrize("status", [1, 37, 124, 255, -15])
def test_failure_record_preserves_innermost_subprocess_status_and_never_message(status):
    def call(*_args, **_kwargs):
        raise subprocess.CalledProcessError(status, ["fixture-secret-command"], stderr="fixture-secret-stderr")
    original = subprocess.run
    subprocess.run = call
    try:
        with pytest.raises(artifacts.ArtifactError) as caught:
            artifacts.Docker().call("inspect", "fixture-secret-image")
    finally:
        subprocess.run = original
    row = artifacts.failure_record(caught.value, "capture")
    assert row["exit_code"] == (status if status > 0 else 128 - status)
    assert row["failure_kind"] == "subprocess"
    assert row["failure_location"].startswith("dev_release_artifacts.py:")
    # Only the bounded, redacted stderr excerpt is public; command/argv/message are not.
    assert row["docker"]["stderr"] == "fixture-secret-stderr"
    assert "fixture-secret" not in json.dumps({k: v for k, v in row.items() if k != "docker"})
    assert "fixture-secret-command" not in json.dumps(row) and "fixture-secret-image" not in json.dumps(row)
    assert artifacts.remote_failure_record(json.dumps(row).encode()) == row


def test_unexpected_data_error_retains_checked_in_source_location():
    with pytest.raises(artifacts.ArtifactError) as caught:
        artifacts._json(b"not json fixture-secret")
    row = artifacts.failure_record(caught.value, "capture")
    assert row["failure_kind"] == "invalid-data"
    assert row["failure_location"].startswith("dev_release_artifacts.py:")
    assert "fixture-secret" not in json.dumps(row)


def test_capture_and_validate_images_reject_conflicting_oci_revisions(tmp_path):
    root = tmp_path / "archives"
    root.mkdir(mode=0o700)
    docker = FakeDocker()
    conflicting_sha = "d" * 40
    docker.images[IDS[0]]["revision"] = conflicting_sha
    checks = []
    lease = lambda: checks.append(True)

    with pytest.raises(artifacts.ArtifactError, match="observed OCI revision conflicts with baseline"):
        artifacts.capture_images(docker=docker, archive_root=root, source_sha=SOURCE, check_lease=lease)

    docker.images[IDS[0]]["revision"] = SOURCE
    bundle = artifacts.capture_images(docker=docker, archive_root=root, source_sha=SOURCE, check_lease=lease)
    bundle["services"]["operator-bff"]["oci_revision"] = conflicting_sha
    raw = artifacts.manifest_bytes(bundle)
    with pytest.raises(artifacts.ArtifactError, match="invalid observed OCI revision"):
        artifacts.validate_images(raw, expected_sha256=hashlib.sha256(raw).hexdigest(),
                                  expected_source_sha=SOURCE, archive_root=root)


def test_save_image_persists_archive_and_rejects_empty_or_differing_overwrite(tmp_path):
    root = tmp_path / "archives"
    root.mkdir(mode=0o700)
    docker = FakeDocker()
    checks = []
    lease = lambda: checks.append(True)

    record = artifacts.save_image(docker=docker, archive_root=root, image_id=IDS[0], check_lease=lease)
    assert checks == [True]
    assert record["name"].startswith(IDS[0].removeprefix("sha256:") + "-")
    target = root / record["name"]
    assert target.is_file()
    digest, size = artifacts._file_digest(target)
    assert record["sha256"] == digest and record["size"] == size

    second = artifacts.save_image(docker=docker, archive_root=root, image_id=IDS[0], check_lease=lease)
    assert second == record

    target.write_bytes(b"tampered")
    with pytest.raises(artifacts.ArtifactError, match="existing image archive differs; refusing overwrite"):
        artifacts.save_image(docker=docker, archive_root=root, image_id=IDS[0], check_lease=lease)

    class EmptyDocker(FakeDocker):
        def call(self, *args, **kwargs):
            if args[:2] == ("image", "save"):
                Path(args[3]).touch()
                return ""
            return super().call(*args, **kwargs)

    with pytest.raises(artifacts.ArtifactError, match="empty image archive"):
        artifacts.save_image(docker=EmptyDocker(), archive_root=root, image_id="sha256:" + "9" * 64, check_lease=lease)




# --- Whole-stack compensation (fake Docker at the real hosted scale) --------

STACK_SIZE = 57
SEALED = artifacts.SERVICES
SCHEDULER = artifacts.CONTROL_SERVICE
OTHERS = tuple(f"svc-{index:02d}" for index in range(1, STACK_SIZE - len(SEALED) - 4)) + ("source-ingest", SCHEDULER, "paper-signal-producer", artifacts.ISSUER_SERVICE)
# Healthy steady scheduler posture; EXCLUSIVE is absent (not empty), FORCE is empty.
STEADY_CONTROL = {"SOURCE_INGEST_CONTROLLER_MODE": "reconcile_only", "SOURCE_INGEST_CONTROLLER_MAX_TICKS": "0",
                  "SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS": "",
                  "SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL": "scheduled_tick"}
# What a bounded refresh caller leaks into a Compose restore.
BOUNDED_CALLER = {"SOURCE_INGEST_CONTROLLER_MODE": "reconcile_and_pull", "SOURCE_INGEST_CONTROLLER_MAX_TICKS": "1",
                  "SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS": "tw-twse-tpex-official-market",
                  "SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS": "tw-twse-tpex-official-market",
                  "SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL": "reconciled_live_proof"}
# Source-ingest API egress posture and what the same bounded caller leaks into it.
API = artifacts.API_SERVICE
STEADY_API = {"PANTHEON_EXTERNAL_EGRESS": "allowlist", "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS": ""}
BOUNDED_API = {"PANTHEON_EXTERNAL_EGRESS": "allowlist",
               "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS": "openapi.twse.com.tw,www.tpex.org.tw"}
# Paper producer capital reader reference: the mounted credential file path is recorded,
# never its value; a restoring caller carries an empty file reference and expression off.
PAPER = artifacts.PAPER_SERVICE
STEADY_PAPER = {"PANTHEON_PAPER_EXPRESSION_LAYER": "on", "PANTHEON_CAPITAL_API_URL": "http://capital:8092",
                "DEPLOYMENT_CAPITAL_SERVICE_TOKEN_FILE": "/run/pantheon-principals/DEPLOYMENT_CAPITAL_SERVICE_TOKEN"}
EMPTY_PAPER_CALLER = {"PANTHEON_PAPER_EXPRESSION_LAYER": "off", "PANTHEON_CAPITAL_API_URL": "http://capital:8092",
                      "DEPLOYMENT_CAPITAL_SERVICE_TOKEN_FILE": ""}
ISSUER = artifacts.ISSUER_SERVICE
STEADY_ISSUER = {"PANTHEON_ENV": "dev", "PANTHEON_DEV_BFF_TENANT_ID": "tenant-dev",
                 "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true"}
# Compose default a restoring caller without the original value produces.
FALSE_ISSUER_CALLER = {**STEADY_ISSUER, "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "false"}
STEADY = {SCHEDULER: STEADY_CONTROL, API: STEADY_API, PAPER: STEADY_PAPER, ISSUER: STEADY_ISSUER}
CALLER = {SCHEDULER: BOUNDED_CALLER, API: BOUNDED_API, PAPER: EMPTY_PAPER_CALLER, ISSUER: FALSE_ISSUER_CALLER}
ONE_SHOT = "minio-init"
TENANT = "tenant-recorded-at-baseline"


def _sid(prefix: str, index: int) -> str:
    return "sha256:" + f"{prefix}{index:02x}".ljust(64, "0")


class StackDocker:
    """54 Compose services, a one-shot init container, shared-image semantics."""

    def __init__(self):
        self.calls = []
        self.names = (*SEALED, *OTHERS, ONE_SHOT)
        assert len(self.names) == STACK_SIZE
        self.images = {}
        self.tags = {}
        self.containers = {}
        self.compose_defaults = {}
        self.stuck = set()          # services a compose "up" fails to move
        self.unhealthy = set()      # services that never become healthy
        self.no_stop = set()        # services that ignore "docker stop"
        self.up_calls = []
        self.wait_fails = False     # "compose up --wait" exits 1 after recreating (health budget)
        self.oom = set()            # services whose container reports OOMKilled
        self.pinned = {}            # service -> digest-pinned Compose image reference
        self.source_scratch = tempfile.TemporaryDirectory(prefix="source-codec-test-")
        self.source_journal = Path(self.source_scratch.name) / "journal.jsonl"
        from services.source_ingestion.requirement_state import market_snapshot_writer_samples
        self.source_journal.write_text(market_snapshot_writer_samples()["official_daily"])
        self.source_codecs = {}  # image id -> exact immutable Git revision
        for index, service in enumerate(self.names):
            image = _sid("a", index)
            self.add_image(image)
            one_shot = service == ONE_SHOT
            self.containers[service] = {
                "cid": f"{index + 1:064x}", "image_id": image,
                "status": "exited" if one_shot else "running", "exit_code": 0,
                "health_test": None if one_shot else ["CMD", "true"],
                "health": None if one_shot else "healthy",
                "env": {"PANTHEON_TENANT_ID": TENANT if service == "source-ingest" else "tenant-" + service,
                        "GIT_SHA": SOURCE}}
            # What Compose would apply without the override: the failure mode
            # seen on source-ingest (tenant reset by a default).
            self.compose_defaults[service] = {"PANTHEON_TENANT_ID": "compose-default", "GIT_SHA": "f" * 40}
            self.tags["pantheon-" + service] = image   # what a plain "compose up" would start
            if service in STEADY:
                self.containers[service].update(control_env=dict(STEADY[service]), restart="unless-stopped")
                self.compose_defaults[service]["control"] = dict(CALLER[service])

    def add_image(self, image):
        self.images[image] = {"id": image, "revision": SOURCE, "repo_digests": None}

    def by_cid(self, cid):
        return next((s, c) for s, c in self.containers.items() if c["cid"] == cid)

    def mutate_to_candidate(self, keep=("grafana-like",)):
        """Whole stack on the rejected candidate except services in ``keep``."""
        for index, (service, row) in enumerate(self.containers.items()):
            if service in keep:
                continue
            image = _sid("c", index)
            self.add_image(image)
            self.tags["pantheon-" + service] = image   # the candidate build moved the names
            row.update(image_id=image, status="running" if service != ONE_SHOT else "exited",
                       health=None if service == ONE_SHOT else "healthy",
                       env={"PANTHEON_TENANT_ID": "compose-default", "GIT_SHA": "f" * 40})
        index = len(self.containers)
        self.containers["candidate-only"] = {
            "cid": f"{index + 1:064x}", "image_id": _sid("c", 99), "status": "running", "exit_code": 0,
            "health_test": ["CMD", "true"], "health": "healthy", "env": {"PANTHEON_TENANT_ID": "x", "GIT_SHA": "f" * 40}}
        self.add_image(_sid("c", 99))

    def call(self, *args, **kwargs):
        self.calls.append(args)
        if args[0] == "run":
            return run_local_source_probe(self, args)
        if args[0] == "ps":
            rows = list(self.containers.items())
            if len(args) > 5:
                service = args[-1].rsplit("=", 1)[1]
                rows = [item for item in rows if item[0] == service]
            return "".join(row["cid"] + "\n" for _, row in rows)
        if args[0] == "inspect":
            service, row = self.by_cid(args[-1])
            if args[2] == "{{json .State.OOMKilled}}":
                return json.dumps(service in self.oom)
            if args[2] == artifacts.STACK_FORMAT:
                return json.dumps({"service": service, "oneoff": "False", "container_number": "1", "image_id": row["image_id"],
                                   "status": row["status"], "exit_code": row["exit_code"],
                                   "health_test": row["health_test"], "health": row["health"]})
            if args[2] == artifacts.STACK_ENV_FORMAT:
                return "".join(json.dumps(f"{k}={v}") + "\n" for k, v in row["env"].items())
            if args[2] == artifacts.SOURCE_PATH_FORMAT:
                return json.dumps("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH=" + str(self.source_journal)) + "\n"
            if args[2] in (artifacts.CONTROL_ENV_FORMAT, artifacts.API_ENV_FORMAT, artifacts.PAPER_ENV_FORMAT,
                           artifacts.ISSUER_ENV_FORMAT):
                keys = artifacts.CONTROL_POSTURE[service][0]
                return "".join(json.dumps(f"{k}={v}") + "\n" for k, v in row.get("control_env", {}).items() if k in keys)
            if args[2] == artifacts.RESTART_FORMAT:
                return json.dumps(row.get("restart", ""))
            if args[2] == artifacts.CONTAINER_FORMAT:
                return json.dumps({"image_id": row["image_id"], "status": row["status"], "health": row["health"]})
        if args[:2] == ("image", "inspect"):
            ref = self.tags.get(args[-1], args[-1])
            if ref not in self.images:
                raise artifacts.ArtifactError("fixture image missing")
            return json.dumps(self.images[ref])
        if args[:2] == ("image", "save"):
            Path(args[3]).write_text(json.dumps(self.images[args[-1]]))
            return ""
        if args[:2] == ("image", "load"):
            row = json.loads(Path(args[-1]).read_text())
            self.images[row["id"]] = row
            return ""
        if args[0] == "tag":
            self.tags[args[2]] = args[1]
            return ""
        if args[0] == "stop":
            service, row = self.by_cid(args[1])
            if service not in self.no_stop:
                row["status"], row["health"] = "exited", None
            return ""
        if args[0] == "start":
            service, row = self.by_cid(args[1])
            row["status"], row["health"] = "running", "healthy"
            return ""
        if args[0] == "compose" and "config" in args:
            if "--profile" not in args:
                return json.dumps({"name": "pantheon"})   # profiled services render only on request
            return json.dumps({"services": {name: ({"image": self.pinned[name]} if name in self.pinned else
                                                   {"build": {"context": "."}, "image": "pantheon-" + name})
                                            for name in self.names}})
        if args[0] == "compose":
            paths = [args[i + 1] for i, value in enumerate(args) if value == "-f"]
            text = Path(paths[-1]).read_text()
            override = json.loads(text.replace("!reset null", "null"))["services"]
            names = [n for n in args[args.index("up") + 1:] if n in self.containers]
            self.up_calls.append({"names": names, "wait": "--wait" in args, "override": override, "text": text})
            for name in names:
                if name in self.stuck:
                    continue
                row = self.containers[name]
                env = dict(self.compose_defaults[name])
                control = env.pop("control", None)
                requested = dict(override[name].get("environment", {}))
                if control is not None:
                    keys = artifacts.CONTROL_POSTURE[name][0]
                    # "!reset" (parsed as null here) removes the key; a caller value never refills it.
                    merged = {**control, **requested}
                    row["control_env"] = {k: v for k, v in merged.items()
                                          if k in keys and (k not in requested or requested[k] is not None)}
                    row["restart"] = override[name].get("restart", "no")
                    requested = {k: v for k, v in requested.items() if k not in keys}
                env.update(requested)
                row.update(image_id=override[name]["image"], env=env,
                           status="exited" if name == ONE_SHOT else "running",
                           health=None if name == ONE_SHOT else ("unhealthy" if name in self.unhealthy else "healthy"))
            if self.wait_fails and "--wait" in args:
                raise artifacts.ArtifactError("Docker artifact operation failed") from \
                    subprocess.CalledProcessError(1, ["docker", *args], stderr="container is unhealthy")
            return ""
        raise AssertionError(args)


def run_local_source_probe(docker, args):
    """Docker transport fixture; codec and lifecycle calls execute for real.

    This proves source behavior locally, not Docker isolation or hosted recovery.
    """
    image = args[args.index("--entrypoint") + 2]
    code = args[args.index("-c") + 1]
    mode, argument = args[-2:]
    bootstrap = ""
    if image in docker.source_codecs:
        ref = docker.source_codecs[image]
        bootstrap = (
            "import sys, services.source_ingestion as package\n"
            "from services.source_ingestion.tests.frozen_source_codec import frozen_source_codec\n"
            f"module=frozen_source_codec({ref!r})\n"
            "sys.modules['services.source_ingestion.requirement_state']=module\n"
            "package.requirement_state=module\n"
        )
    result = subprocess.run([sys.executable, "-c", bootstrap + code, mode, argument],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise artifacts.ArtifactError("local codec subprocess failed")
    return result.stdout


class Clock:
    def __init__(self):
        self.now, self.sleeps = 0.0, 0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.sleeps += 1


@pytest.fixture
def stack_case(tmp_path):
    root = tmp_path / "archives"
    root.mkdir(mode=0o700)
    docker = StackDocker()
    lease = lambda: None
    bundle = artifacts.capture_images(docker=docker, archive_root=root, source_sha=SOURCE, check_lease=lease)
    stack = artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lease)
    compose = tmp_path / "compose.json"
    compose.write_text(json.dumps({"services": {s: {"build": "."} for s in docker.names}}))
    baseline = {service: dict(row) for service, row in docker.containers.items()}
    return root, docker, lease, bundle, stack, compose, baseline


def restore_stack(case, **overrides):
    root, docker, lease, bundle, stack, compose, _ = case
    raw = artifacts.manifest_bytes(bundle)
    clock = Clock()
    params = dict(expected_sha256=hashlib.sha256(raw).hexdigest(), expected_source_sha=SOURCE,
                  archive_root=root, compose_files=((compose, hashlib.sha256(compose.read_bytes()).hexdigest()),),
                  docker=docker, check_lease=lease, environment="dev", stack=stack,
                  sleep=clock.sleep, monotonic=clock.monotonic)
    params.update(overrides)
    return artifacts.restore_images(raw, **params), clock


def test_stack_baseline_records_every_service_and_adds_no_archive(stack_case):
    root, docker, _, bundle, stack, _, baseline = stack_case
    assert set(stack["services"]) == set(docker.names) and len(stack["services"]) == STACK_SIZE
    assert stack["schema_version"] == artifacts.STACK_SCHEMA
    assert stack["services"][ONE_SHOT]["state"] == "completed"
    assert stack["services"]["source-ingest"]["env"]["PANTHEON_TENANT_ID"] == TENANT
    # The sealed bundle is unchanged: three services, three archives, original schema.
    assert bundle["schema_version"] == artifacts.SCHEMA and set(bundle["services"]) == set(SEALED)
    assert len(list(root.glob("*.tar"))) == len(bundle["archives"]) == 3
    assert not [call for call in docker.calls if call[:2] == ("image", "save")][3:]
    # Every recorded image is held under the tag the deploy prune step maintains.
    for service, row in stack["services"].items():
        assert docker.tags[f"pantheon-protect/{service}:{row['image_id'][7:19]}"] == row["image_id"]
    assert artifacts.validate_stack(stack, bundle=bundle) == stack


def test_whole_stack_success_restores_all_54_and_keeps_tenant(stack_case):
    _, docker, _, _, stack, _, baseline = stack_case
    docker.mutate_to_candidate(keep=("svc-03",))
    before_kept = dict(docker.containers["svc-03"])
    result, _ = restore_stack(stack_case)
    for service in docker.names:
        assert docker.containers[service]["image_id"] == baseline[service]["image_id"], service
    # Recorded tenant and GIT_SHA survive; Compose defaults never leak back in.
    assert docker.containers["source-ingest"]["env"]["PANTHEON_TENANT_ID"] == TENANT
    assert all(docker.containers[s]["env"] == baseline[s]["env"] for s in docker.names if s != "svc-03")
    recreated = {name for call in docker.up_calls for name in call["names"]}
    # Already on its recorded image: untouched, never recreated.
    assert "svc-03" not in recreated and docker.containers["svc-03"] == before_kept
    assert result["recreated_services"] == sorted(recreated)
    assert result["started_services"] == []
    assert docker.containers["candidate-only"]["status"] == "exited"
    assert result["stack"]["candidate_only_stopped"] == ["candidate-only"]
    assert set(result["stack"]["services"]) == set(docker.names)
    assert all(row["baseline_image_id"] == row["observed_image_id"] == stack["services"][s]["image_id"]
               for s, row in result["stack"]["services"].items())
    # One-shot init: exited 0 is a pass, and it is never restored with --wait.
    one_shot = next(call for call in docker.up_calls if ONE_SHOT in call["names"])
    assert one_shot["wait"] is False and docker.containers[ONE_SHOT]["status"] == "exited"
    # The sealed three keep their existing wait budget and agora healthcheck override.
    sealed = docker.up_calls[0]
    assert sealed["names"] == list(SEALED) and sealed["wait"] is True
    assert sealed["override"]["agora-interaction-worker"]["healthcheck"] == {"timeout": "30s"}
    assert sealed["override"]["operator-bff"]["environment"]["GIT_SHA"] == SOURCE
    ingest = next(call for call in docker.up_calls if "source-ingest" in call["names"])
    assert ingest["override"]["source-ingest"]["environment"]["PANTHEON_TENANT_ID"] == TENANT


def test_missing_recorded_image_is_named_and_nothing_is_mutated(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    docker.mutate_to_candidate()
    del docker.images[stack["services"]["svc-17"]["image_id"]]
    del docker.images[stack["services"]["svc-30"]["image_id"]]
    docker.calls.clear()
    with pytest.raises(artifacts.StackImageMissing) as error:
        restore_stack(stack_case)
    assert error.value.services == ("svc-17", "svc-30")
    assert "svc-17" in str(error.value) and "svc-30" in str(error.value)
    assert not [c for c in docker.calls if c[0] in ("compose", "stop", "start") or c[:2] == ("image", "load")]


def test_missing_image_at_capture_is_named(tmp_path):
    root = tmp_path / "a"
    root.mkdir(mode=0o700)
    docker = StackDocker()
    del docker.images[docker.containers["svc-05"]["image_id"]]
    with pytest.raises(artifacts.StackImageMissing) as error:
        artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lambda: None)
    assert error.value.services == ("svc-05",)


def test_candidate_only_service_is_stopped_and_a_survivor_fails_the_proof(stack_case):
    _, docker, _, _, _, _, _ = stack_case
    docker.mutate_to_candidate()
    docker.no_stop.add("candidate-only")
    with pytest.raises(artifacts.StackMixedError) as error:
        restore_stack(stack_case)
    assert error.value.services == ("candidate-only",)
    assert str(error.value) == "stack is mixed: candidate-only"


def test_wrong_image_after_restore_fails_fast_naming_the_service(stack_case):
    _, docker, _, _, _, _, _ = stack_case
    docker.mutate_to_candidate()
    docker.stuck.update({"svc-09", "svc-10"})
    with pytest.raises(artifacts.StackMixedError) as error:
        restore_stack(stack_case)
    assert error.value.services == ("svc-09", "svc-10")


def test_unhealthy_service_fails_only_after_the_stated_budget(stack_case):
    _, docker, _, _, _, _, _ = stack_case
    docker.mutate_to_candidate()
    docker.unhealthy.add("svc-20")
    result, clock = restore_stack(stack_case, readback_seconds=60)
    assert clock.now >= 60  # polled for the whole stated budget before naming the residual
    assert result["residual_unhealthy"] == {"svc-20": "not_healthy"}


def _recapture_with_unhealthy(stack_case, service):
    _, docker, lease, _, _, _, _ = stack_case
    docker.containers[service]["health"] = "unhealthy"
    stack = artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lease)
    return docker, stack


def test_service_unhealthy_at_capture_restored_unhealthy_passes_and_is_reported(stack_case):
    docker, stack = _recapture_with_unhealthy(stack_case, "svc-20")
    assert stack["services"]["svc-20"]["healthy_at_capture"] is False
    assert stack["services"]["svc-21"]["healthy_at_capture"] is True
    docker.mutate_to_candidate()
    docker.unhealthy.add("svc-20")
    result, _ = restore_stack(stack_case, stack=stack, readback_seconds=60)
    assert result["unhealthy_at_capture"] == {"svc-20": "unhealthy"}


def test_service_healthy_at_capture_restored_unhealthy_still_fails_after_budget(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    assert stack["services"]["svc-20"]["healthy_at_capture"] is True
    docker.mutate_to_candidate()
    docker.unhealthy.add("svc-20")
    # Same image as baseline, health unchanged by the restore: named residual, not a stop.
    result, _ = restore_stack(stack_case, readback_seconds=60)
    assert result["residual_unhealthy"] == {"svc-20": "not_healthy"}
    assert result["verdict"] == "restored; svc-20 unhealthy: not_healthy"
    for service in docker.names:
        assert docker.containers[service]["image_id"] == stack_case[6][service]["image_id"], service


def test_unhealthy_at_capture_does_not_excuse_image_mismatch(stack_case):
    docker, stack = _recapture_with_unhealthy(stack_case, "svc-20")
    docker.mutate_to_candidate()
    docker.stuck.add("svc-20")
    with pytest.raises(artifacts.StackMixedError) as error:
        restore_stack(stack_case, stack=stack, readback_seconds=60)
    assert error.value.services == ("svc-20",)


def test_baseline_without_capture_health_field_still_requires_healthy(stack_case):
    _, docker, _, bundle, stack, _, _ = stack_case
    legacy = copy.deepcopy(stack)
    for row in legacy["services"].values():
        del row["healthy_at_capture"]
    assert artifacts.validate_stack(legacy, bundle=bundle) == legacy      # new reader reads old baseline
    assert artifacts.validate_stack(stack, bundle=bundle) == stack        # and the new baseline
    docker.mutate_to_candidate()
    docker.unhealthy.add("svc-20")
    result, _ = restore_stack(stack_case, stack=legacy, readback_seconds=60)
    assert result["residual_unhealthy"] == {"svc-20": "not_healthy"}  # still not silently healthy


def test_previous_version_baseline_shape_is_the_new_shape_minus_one_optional_key(stack_case):
    # A reader at the previous script version validates exactly the old key set; the
    # new field is the only difference, and it is optional for the current reader.
    _, _, _, _, stack, _, _ = stack_case
    for row in stack["services"].values():
        assert set(row) - {"healthy_at_capture"} <= {"image_id", "state", "has_healthcheck", "env", "control", "source_snapshot"}


def test_slow_service_that_becomes_healthy_within_budget_passes(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    docker.mutate_to_candidate()
    original = docker.call
    state = {"polls": 0}

    def slow(*args, **kwargs):
        if args[0] == "inspect" and args[2] == artifacts.STACK_FORMAT and docker.by_cid(args[-1])[0] == "source-ingest" and \
                docker.containers["source-ingest"]["image_id"] == stack["services"]["source-ingest"]["image_id"]:
            state["polls"] += 1
            if state["polls"] < 20:      # ~110 s at the 5 s poll interval
                docker.containers["source-ingest"]["health"] = "starting"
            else:
                docker.containers["source-ingest"]["health"] = "healthy"
        return original(*args, **kwargs)

    docker.call = slow
    _, clock = restore_stack(stack_case)
    assert 0 < clock.now <= artifacts.STACK_READBACK_SECONDS and clock.sleeps >= 15


def test_recreated_service_with_compose_default_environment_fails_the_proof(stack_case):
    _, docker, _, _, _, _, _ = stack_case
    docker.mutate_to_candidate()
    original = docker.call

    def reset_tenant(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[0] == "compose":
            docker.containers["source-ingest"]["env"]["PANTHEON_TENANT_ID"] = "compose-default"
        return result

    docker.call = reset_tenant
    with pytest.raises(artifacts.StackMixedError) as error:
        restore_stack(stack_case)
    assert error.value.services == ("source-ingest",)


def test_stopped_service_on_recorded_image_is_started_not_recreated(stack_case):
    _, docker, _, _, _, _, _ = stack_case
    docker.mutate_to_candidate(keep=("svc-04",))
    docker.containers["svc-04"]["status"], docker.containers["svc-04"]["health"] = "exited", None
    result, _ = restore_stack(stack_case)
    assert docker.containers["svc-04"]["status"] == "running"
    assert not any("svc-04" in call["names"] for call in docker.up_calls)
    assert result["started_services"] == ["svc-04"]
    assert "svc-04" not in result["recreated_services"]


def test_three_image_restore_without_stack_leaves_the_rest_alone(stack_case):
    _, docker, _, _, _, _, _ = stack_case
    docker.mutate_to_candidate()
    others = {s: dict(r) for s, r in docker.containers.items() if s not in SEALED}
    root, _, lease, bundle, _, compose, _ = stack_case
    raw = artifacts.manifest_bytes(bundle)
    result = artifacts.restore_images(
        raw, expected_sha256=hashlib.sha256(raw).hexdigest(), expected_source_sha=SOURCE, archive_root=root,
        compose_files=((compose, hashlib.sha256(compose.read_bytes()).hexdigest()),),
        docker=docker, check_lease=lease, environment="dev")
    assert set(result) == {"image_readback_verified", "services"}
    assert [call["names"] for call in docker.up_calls] == [list(SEALED)]
    assert {s: r for s, r in docker.containers.items() if s not in SEALED} == others
    assert "environment" not in docker.up_calls[0]["override"]["operator-bff"]


@pytest.mark.parametrize("change", ["extra_field", "bad_image", "sealed_mismatch", "oneshot_health", "bad_env"])
def test_stack_validation_rejects_tampering(stack_case, change):
    _, _, _, bundle, stack, _, _ = stack_case
    value = copy.deepcopy(stack)
    if change == "extra_field":
        value["services"]["svc-01"]["extra"] = 1
    elif change == "bad_image":
        value["services"]["svc-01"]["image_id"] = "latest"
    elif change == "sealed_mismatch":
        value["services"]["operator-bff"]["image_id"] = _sid("d", 1)
    elif change == "oneshot_health":
        value["services"][ONE_SHOT]["has_healthcheck"] = True
    else:
        value["services"]["svc-01"]["env"]["EXTRA"] = "x"
    with pytest.raises(artifacts.ArtifactError):
        artifacts.validate_stack(value, bundle=bundle)


def test_unlabeled_third_party_services_are_recorded_and_restored_without_invented_env(stack_case):
    root, docker, lease, _, _, compose, _ = stack_case
    third_party = ("svc-10", ONE_SHOT)
    for service in third_party:
        docker.containers[service]["env"] = {}
        docker.compose_defaults[service] = {}
        docker.images[docker.containers[service]["image_id"]]["revision"] = None
    stack = artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lease)
    for service in third_party:
        assert stack["services"][service]["env"] == {"PANTHEON_TENANT_ID": None, "GIT_SHA": None}
    artifacts.validate_stack(stack)
    case = (root, docker, lease, stack_case[3], stack, compose, None)
    docker.mutate_to_candidate()
    for service in third_party:
        docker.containers[service]["env"] = {}
    restore_stack(case)
    for service in third_party:
        assert docker.containers[service]["image_id"] == stack["services"][service]["image_id"]
        assert docker.containers[service]["env"] == {}
        for call in docker.up_calls:
            if service in call["override"]:
                assert "environment" not in call["override"][service]


def _docker_daemon():
    if not shutil.which("docker"):
        return None
    try:
        out = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"], capture_output=True,
                             text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else None


def test_importing_module_makes_no_docker_call(tmp_path):
    stub = tmp_path / "bin" / "docker"
    stub.parent.mkdir()
    log = tmp_path / "calls.log"
    stub.write_text(f'#!/bin/sh\necho "$@" >> {log}\nexit 1\n')
    stub.chmod(0o755)
    env = dict(os.environ, PATH=f"{stub.parent}:{os.environ['PATH']}")
    root = Path(__file__).resolve().parent.parent
    out = subprocess.run([sys.executable, "-c", "import scripts.test_dev_release_artifacts"],
                         cwd=root, env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert not log.exists()


def test_image_format_against_real_docker_for_all_label_shapes(tmp_path):
    # Probe lazily: a module-level skipif would run `docker` at import time, and
    # other suites (restore chain) import this module with a stub docker on PATH.
    if _docker_daemon() is None:
        pytest.skip("no reachable Docker daemon")
    tag = "pantheon-imgfmt-test-" + os.urandom(4).hex()
    names = {"nolabels": f"{tag}:nolabels", "other": f"{tag}:other", "rev": f"{tag}:rev"}
    revision = "b" * 40
    try:
        empty = subprocess.run(["tar", "cf", "-", "--files-from", "/dev/null"], capture_output=True, check=True).stdout
        subprocess.run(["docker", "import", "-", names["nolabels"]], input=empty, capture_output=True, check=True)
        subprocess.run(["docker", "import", "--change", 'LABEL some.other="x"', "-", names["other"]],
                       input=empty, capture_output=True, check=True)
        subprocess.run(["docker", "import", "--change", f'LABEL org.opencontainers.image.revision="{revision}"',
                        "-", names["rev"]], input=empty, capture_output=True, check=True)
        rows = {}
        for key, name in names.items():
            raw = subprocess.run(["docker", "image", "inspect", "--format", artifacts.IMAGE_FORMAT, name],
                                 capture_output=True, text=True, check=True).stdout
            rows[key] = json.loads(raw)
        assert rows["nolabels"]["revision"] is None
        assert rows["other"]["revision"] is None
        assert rows["rev"]["revision"] == revision
        assert all(artifacts.IMAGE.fullmatch(row["id"]) for row in rows.values())
    finally:
        for name in names.values():
            subprocess.run(["docker", "image", "rm", "-f", name], capture_output=True)


def test_restore_repoints_every_compose_image_name_to_the_baseline(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    docker.mutate_to_candidate()
    assert all(docker.tags["pantheon-" + s].startswith("sha256:c") for s in docker.names if s != "grafana-like")
    restore_stack(stack_case)
    assert len(stack["services"]) == STACK_SIZE
    for service, row in stack["services"].items():
        assert docker.tags["pantheon-" + service] == row["image_id"], service
    assert any(call[:5] == ("compose", "-p", "pantheon", "--profile", "*") and "config" in call for call in docker.calls)
    # protect tags are unchanged in kind and nothing was pruned
    assert any(t.startswith("pantheon-protect/") for t in docker.tags)
    assert not any(call[:2] in (("image", "rm"), ("image", "prune")) for call in docker.calls)


def test_readback_names_service_whose_compose_image_still_resolves_to_candidate(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    docker.mutate_to_candidate()
    real = docker.call

    def call(*args, **kwargs):
        result = real(*args)
        if args[0] == "tag" and args[2] == "pantheon-svc-03":
            docker.tags["pantheon-svc-03"] = _sid("c", 3)   # tag did not stick
        return result

    docker.call = call
    with pytest.raises(artifacts.StackMixedError) as caught:
        restore_stack(stack_case)
    assert caught.value.services == ("svc-03",)
    assert "svc-03" in str(caught.value)


PINS = {"svc-01": "nats:2.11-alpine@sha256:" + "1" * 64, "svc-02": "postgres:16-alpine@sha256:" + "2" * 64,
        "svc-03": "redis:7-alpine@sha256:" + "3" * 64, "svc-04": "busybox:1.36@sha256:" + "4" * 64}


def pin_stack(docker):
    docker.pinned = dict(PINS)
    for service, ref in PINS.items():
        docker.tags[ref] = docker.containers[service]["image_id"]


def test_restore_skips_digest_pinned_refs_and_still_repoints_the_rest(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    pin_stack(docker)
    docker.mutate_to_candidate()
    for service, ref in PINS.items():
        docker.tags[ref] = stack["services"][service]["image_id"]  # a digest pin never drifts
    result, _ = restore_stack(stack_case)
    tagged = {call[2] for call in docker.calls if call[0] == "tag"}
    assert not tagged & set(PINS.values())
    assert all("pantheon-" + s in tagged for s in docker.names if s not in PINS)
    assert all(docker.tags["pantheon-" + s] == stack["services"][s]["image_id"] for s in docker.names if s not in PINS)
    assert set(result["stack"]["services"]) == set(stack["services"])


def test_digest_pinned_ref_not_resolving_to_recorded_image_fails_closed_naming_service(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    pin_stack(docker)
    docker.tags[PINS["svc-02"]] = _sid("c", 2)
    docker.add_image(_sid("c", 2))
    with pytest.raises(artifacts.StackMixedError) as caught:
        restore_stack(stack_case)
    assert caught.value.services == ("svc-02",)


def test_readback_checks_pinned_and_plain_refs_together(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    pin_stack(docker)
    refs = {**PINS, "svc-05": "pantheon-svc-05"}
    docker.tags["pantheon-svc-05"] = _sid("c", 5)
    docker.add_image(_sid("c", 5))
    with pytest.raises(artifacts.StackMixedError) as caught:
        artifacts.readback_stack(stack, docker=docker, check_lease=lambda: None, compose_refs=refs)
    assert caught.value.services == ("svc-05",)


@pytest.mark.parametrize("bad", ["nats@sha256:abc", "nats@sha512:" + "1" * 64, "nats@" + "1" * 64,
                                 "-nats@sha256:" + "1" * 64, "nats @sha256:" + "1" * 64, "@sha256:" + "1" * 64])
def test_malformed_compose_reference_still_fails_closed(stack_case, bad):
    _, docker, _, _, stack, _, _ = stack_case
    docker.pinned = {"svc-01": bad}
    with pytest.raises(artifacts.StackError) as caught:
        restore_stack(stack_case)
    assert "svc-01" in str(caught.value)


def test_restore_preserves_source_scheduler_and_api_posture_against_a_bounded_caller(stack_case):
    _, docker, _, _, stack, _, baseline = stack_case
    recorded = stack["services"][SCHEDULER]["control"]
    assert recorded["restart"] == "unless-stopped"
    # Absent stays null, empty stays empty; nothing outside the named keys (no token) is recorded.
    assert recorded["env"]["SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS"] is None
    assert recorded["env"]["SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS"] == ""
    assert set(stack["services"][API]["control"]["env"]) == set(artifacts.API_ENV_KEYS)
    docker.mutate_to_candidate()
    for service in (SCHEDULER, API, PAPER, ISSUER):
        docker.containers[service]["control_env"] = dict(CALLER[service])
        docker.containers[service].update(restart="no")
    docker.containers[SCHEDULER].update(status="exited", exit_code=1, health=None)
    result, _ = restore_stack(stack_case)
    for service in (SCHEDULER, API, PAPER, ISSUER):
        row = docker.containers[service]
        assert row["control_env"] == baseline[service]["control_env"] == STEADY[service]
        assert row["restart"] == "unless-stopped" and row["status"] == "running"
        assert service in result["recreated_services"]


def test_paper_reader_reference_is_recorded_without_any_credential(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    recorded = stack["services"][PAPER]["control"]["env"]
    assert recorded == STEADY_PAPER and set(recorded) == set(artifacts.PAPER_ENV_KEYS)
    assert "DEPLOYMENT_CAPITAL_SERVICE_TOKEN" not in recorded
    assert "DEPLOYMENT_CAPITAL_SERVICE_TOKEN=" not in json.dumps(stack)


def test_paper_producer_absent_reference_stays_absent(stack_case):
    stack = json.loads(json.dumps(stack_case[4]))
    stack["services"][PAPER]["control"]["env"]["DEPLOYMENT_CAPITAL_SERVICE_TOKEN_FILE"] = None
    assert artifacts.validate_stack(stack) is stack


def test_exited_scheduler_on_recorded_image_with_bounded_posture_is_recreated_not_started(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    docker.containers[SCHEDULER]["control_env"] = dict(BOUNDED_CALLER)
    docker.containers[SCHEDULER].update(status="exited", exit_code=1, health=None)
    result, _ = restore_stack(stack_case)
    assert SCHEDULER in result["recreated_services"] and SCHEDULER not in result["started_services"]
    assert docker.containers[SCHEDULER]["control_env"] == STEADY_CONTROL


def test_matching_scheduler_posture_is_left_alone(stack_case):
    result, _ = restore_stack(stack_case)
    assert SCHEDULER not in result["recreated_services"] and API not in result["recreated_services"]


@pytest.mark.parametrize("service", [SCHEDULER, API, PAPER, ISSUER])
def test_readback_fails_closed_on_source_posture_drift(stack_case, service):
    _, docker, _, _, stack, _, _ = stack_case
    docker.containers[service]["control_env"] = dict(CALLER[service])
    docker.stuck.add(service)
    with pytest.raises(artifacts.StackMixedError) as caught:
        restore_stack(stack_case)
    assert service in caught.value.services


@pytest.mark.parametrize("service", [SCHEDULER, API, PAPER, ISSUER])
def test_running_source_service_without_control_posture_is_invalid(stack_case, service):
    # No legacy shim: a capture lacking the required posture cannot prove restoration.
    stack = json.loads(json.dumps(stack_case[4]))
    del stack["services"][service]["control"]
    with pytest.raises(artifacts.ArtifactError):
        artifacts.validate_stack(stack)


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI absent")
def test_real_compose_render_ignores_a_bounded_caller_for_every_recorded_key(stack_case, tmp_path):
    # Fake Docker cannot prove Compose semantics: render the real file with the real override.
    _, docker, _, _, stack, _, _ = stack_case
    docker.mutate_to_candidate()
    restore_stack(stack_case)
    text = next(c for c in docker.up_calls if SCHEDULER in c["names"])["text"]
    override = tmp_path / "override.yml"
    override.write_text(text)
    caller = {**BOUNDED_CALLER, **BOUNDED_API, "SOURCE_INGEST_CONTROLLER_RESTART_POLICY": "no",
              "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "false"}
    repo = Path(__file__).resolve().parent.parent
    run = subprocess.run(["docker", "compose", "-f", str(repo / "docker-compose.yml"), "-f", str(override),
                          "--profile", "root", "--profile", "dev-paper-principals", "config", "--format", "json"],
                         capture_output=True, text=True, env={**os.environ, **caller}, cwd=repo)
    if run.returncode:
        pytest.skip("docker compose cannot render the repository file in this environment")
    rendered = json.loads(run.stdout)["services"]
    for service in (SCHEDULER, API, PAPER, ISSUER):
        recorded = stack["services"][service]["control"]
        env = rendered[service]["environment"]
        for key, value in recorded["env"].items():
            assert (env.get(key) if value is not None else env.get(key, "<absent>")) == (
                value if value is not None else "<absent>"), key
        assert rendered[service]["restart"] == recorded["restart"]


def test_control_posture_validation_rejects_tampering(stack_case):
    stack = stack_case[4]
    for mutate in (lambda v: v["services"]["svc-01"].update(control={"env": {}, "restart": "no"}),
                   lambda v: v["services"][SCHEDULER]["control"].update(restart="sometimes"),
                   lambda v: v["services"][API]["control"]["env"].update(TOKEN="x"),
                   lambda v: v["services"][SCHEDULER]["control"]["env"].update(TOKEN="x")):
        value = json.loads(json.dumps(stack))
        mutate(value)
        with pytest.raises(artifacts.ArtifactError):
            artifacts.validate_stack(value)


def test_source_restore_rejects_exact_bee_before_any_owner_switch(stack_case):
    from services.source_ingestion.requirement_state import market_snapshot_writer_samples
    root, docker, _, _, stack, _, _ = stack_case
    samples = market_snapshot_writer_samples()
    retained = stack["services"][artifacts.API_SERVICE]["image_id"]
    docker.source_codecs[retained] = "bee62bc2978618539984aff9db136b064adc14a0"
    docker.source_journal.write_text(samples["official_daily"] * 4882 + samples["collector_close"])
    docker.mutate_to_candidate()
    before_data = docker.source_journal.read_bytes()
    before_owners = copy.deepcopy(docker.containers)
    docker.calls.clear()
    with pytest.raises(artifacts.SourceCompatibilityError, match="point_schema at journal line 4883") as caught:
        restore_stack(stack_case)
    assert docker.source_journal.read_bytes() == before_data
    assert docker.containers == before_owners
    assert not any(call[0] in ("compose", "stop", "start", "tag") for call in docker.calls)
    record = artifacts.failure_record(caught.value, "restore")
    assert record["source_compatibility"] == {"reason": "point_schema", "line": 4883}
    assert artifacts.remote_failure_record(json.dumps(record).encode()) == record
    assert str(root) not in json.dumps(record)


def test_source_writer_refused_before_extended_v1_can_poison_bee(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    retained = stack["services"][artifacts.API_SERVICE]["image_id"]
    docker.source_codecs[retained] = "bee62bc2978618539984aff9db136b064adc14a0"
    writer = _sid("f", 88)
    before = docker.source_journal.read_bytes()
    owners = copy.deepcopy(docker.containers)
    with pytest.raises(artifacts.SourceCompatibilityError):
        artifacts.qualify_source_writer(docker=docker, retained_image=retained,
                                         writer_image=writer, check_lease=lambda: None)
    assert docker.source_journal.read_bytes() == before
    assert docker.containers == owners
    assert not docker.up_calls
    probes = [call for call in docker.calls if call[0] == "run"]
    assert probes
    for call in probes:
        assert call[call.index("--network") + 1] == "none"
        assert "--read-only" in call and "--cap-drop" in call
        if call[-2] == "journal":
            assert call[call.index("--volumes-from") + 1].endswith(":ro")
        else:
            assert "--volumes-from" not in call  # synthetic writer never sees owner data


def test_compatible_retained_70a_and_current_writer_preserve_every_form(stack_case):
    from services.source_ingestion.requirement_state import market_snapshot_writer_samples
    _, docker, _, _, stack, _, _ = stack_case
    retained = stack["services"][artifacts.API_SERVICE]["image_id"]
    docker.source_codecs[retained] = "70a5bb860e855beacd14445c29bff64ccfa7e8f2"
    # Both readers must consume historical extended-v1 as well as the synthetic
    # writer protocol, using their actual complete codecs and checksums.
    docker.source_journal.write_text("".join(market_snapshot_writer_samples().values()))
    before = docker.source_journal.read_bytes()
    proof = artifacts.qualify_source_writer(docker=docker, retained_image=retained,
                                             writer_image=_sid("f", 88), check_lease=lambda: None)
    assert proof["retained"]["journal_sha256"] == hashlib.sha256(before).hexdigest()
    assert proof["retained"]["projection_sha256"] == proof["writer"]["projection_sha256"]
    assert docker.source_journal.read_bytes() == before
    assert not docker.up_calls


def test_source_capture_cannot_seal_an_already_incompatible_reader(stack_case):
    from services.source_ingestion.requirement_state import market_snapshot_writer_samples
    _, docker, _, _, stack, _, _ = stack_case
    retained = stack["services"][artifacts.API_SERVICE]["image_id"]
    docker.source_codecs[retained] = "bee62bc2978618539984aff9db136b064adc14a0"
    docker.source_journal.write_text(market_snapshot_writer_samples()["collector_close"])
    docker.calls.clear()
    with pytest.raises(artifacts.SourceCompatibilityError, match="point_schema"):
        artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lambda: None)
    assert not any(call[0] in ("compose", "stop", "start", "tag") for call in docker.calls)


def test_exited_zero_initializer_image_still_fails_exact_stack_readback(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    expected = stack["services"][ONE_SHOT]
    assert expected["state"] == "completed"
    docker.containers[ONE_SHOT]["image_id"] = _sid("f", 88)
    with pytest.raises(artifacts.StackMixedError) as caught:
        artifacts.readback_stack(stack, docker=docker, check_lease=lambda: None)
    assert ONE_SHOT in caught.value.services


def test_memory_index_pair_survives_capture_and_whole_stack_rollback(tmp_path, monkeypatch):
    # Exercise the existing arbitrary-service restore path with both new images.
    # Keep total fixture scale unchanged and preserve the sealed three-image bundle.
    monkeypatch.setattr(sys.modules[__name__], "OTHERS", (*OTHERS[:-2], "hindsight", "memory-index-postgres"))
    case = stack_case.__wrapped__(tmp_path)
    _, docker, _, _, stack, _, _ = case
    for name in artifacts.MEMORY_INDEX_SERVICES:
        assert name in stack["services"]
        assert docker.tags[artifacts._protect_tag(name, stack["services"][name]["image_id"])]
    docker.mutate_to_candidate()
    restore_stack(case)
    for name in artifacts.MEMORY_INDEX_SERVICES:
        assert docker.containers[name]["image_id"] == stack["services"][name]["image_id"]
    assert not any(call[0] in ("volume", "rm") or "--volumes" in call for call in docker.calls)


@pytest.mark.parametrize("remaining", ["hindsight", "memory-index-postgres"])
def test_half_memory_index_cannot_become_a_rollback_baseline(stack_case, remaining):
    stack = copy.deepcopy(stack_case[4])
    stack["services"][remaining] = copy.deepcopy(stack["services"]["svc-01"])
    with pytest.raises(artifacts.ArtifactError, match="requires both"):
        artifacts.validate_stack(stack)


def _recapture_issuer(stack_case, value):
    """Re-capture the baseline after setting the running issuer's recorded flag (None = absent)."""
    root, docker, source_sha = stack_case[0], stack_case[1], None
    env = docker.containers[ISSUER]["control_env"]
    if value is None:
        env.pop("PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED")
    else:
        env["PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED"] = value
    stack = artifacts.capture_stack(docker=docker, source_sha=stack_case[4]["source_sha"], check_lease=lambda: None)
    return stack


@pytest.mark.parametrize("caller", [FALSE_ISSUER_CALLER, {"PANTHEON_ENV": "dev", "PANTHEON_DEV_BFF_TENANT_ID": "tenant-dev"}])
def test_captured_true_issuer_flag_survives_caller_false_or_absent(stack_case, caller):
    _, docker, _, _, stack, _, _ = stack_case
    assert stack["services"][ISSUER]["control"]["env"] == STEADY_ISSUER
    docker.mutate_to_candidate()
    docker.containers[ISSUER]["control_env"] = dict(caller)
    docker.compose_defaults[ISSUER]["control"] = dict(caller)
    restore_stack(stack_case)
    assert docker.containers[ISSUER]["control_env"] == STEADY_ISSUER


@pytest.mark.parametrize("flag", ["false", None])
def test_captured_false_or_absent_issuer_flag_never_becomes_true(stack_case, flag):
    _, docker, _, _, _, _, _ = stack_case
    stack = _recapture_issuer(stack_case, flag)
    assert stack["services"][ISSUER]["control"]["env"]["PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED"] == flag
    docker.compose_defaults[ISSUER]["control"] = dict(STEADY_ISSUER)  # a true caller must not leak in
    docker.mutate_to_candidate()
    stack_case = (*stack_case[:4], stack, *stack_case[5:])
    restore_stack(stack_case)
    assert docker.containers[ISSUER]["control_env"].get("PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED") == flag


def test_mismatched_restored_issuer_posture_is_rejected(stack_case):
    _, docker, _, _, _, _, _ = stack_case
    docker.containers[ISSUER]["control_env"] = dict(FALSE_ISSUER_CALLER)
    docker.stuck.add(ISSUER)
    with pytest.raises(artifacts.StackMixedError) as caught:
        restore_stack(stack_case)
    assert ISSUER in caught.value.services


def test_issuer_baseline_records_no_jwt_secret_or_token(stack_case, capsys):
    _, docker, _, _, _, _, _ = stack_case
    secret, token = "s" * 40, "t" * 40
    # The fake filters control_env by the allowed keys exactly as the Docker inspect format does.
    docker.containers[ISSUER]["control_env"].update(
        PANTHEON_DEV_BFF_JWT_SECRET=secret, PANTHEON_DEV_PAPER_PRINCIPAL_TOKEN=token)
    stack = artifacts.capture_stack(docker=docker, source_sha=stack_case[4]["source_sha"], check_lease=lambda: None)
    text = json.dumps(stack)
    names = ("PANTHEON_DEV_BFF_JWT_SECRET", "PANTHEON_DEV_PAPER_PRINCIPAL_TOKEN")
    assert not any(n in text for n in names) and secret not in text and token not in text
    assert set(stack["services"][ISSUER]["control"]["env"]) == set(artifacts.ISSUER_ENV_KEYS)
    # Successful restore and failing diagnostic output must also exclude the names and values.
    docker.mutate_to_candidate()
    docker.containers[ISSUER]["control_env"].update(PANTHEON_DEV_BFF_JWT_SECRET=secret)
    restore_stack((*stack_case[:4], stack, *stack_case[5:]))
    docker.containers[ISSUER]["control_env"] = dict(FALSE_ISSUER_CALLER, PANTHEON_DEV_BFF_JWT_SECRET=secret)
    docker.stuck.add(ISSUER)
    with pytest.raises(artifacts.StackMixedError) as caught:
        restore_stack((*stack_case[:4], stack, *stack_case[5:]))
    out = capsys.readouterr()
    diagnostic = str(caught.value) + repr(caught.value.services) + out.out + out.err
    assert secret not in diagnostic and token not in diagnostic and not any(n in diagnostic for n in names)


def test_legacy_issuer_baseline_without_posture_is_rejected_not_migrated(stack_case):
    # Explicit limitation: a sealed baseline taken before this posture existed is never
    # upgraded or given invented values; it recovers through its original pinned controller.
    stack = json.loads(json.dumps(stack_case[4]))
    del stack["services"][ISSUER]["control"]
    with pytest.raises(artifacts.ArtifactError):
        artifacts.validate_stack(stack)


# --- Source journal streaming qualification (DEV-SOURCE-JOURNAL-QUALIFY-STREAMING-R2) ---

_HWM_WRAPPER = r"""
import atexit, os, sys
def _report():
    peak = None
    try:
        with open("/proc/self/status") as handle:
            for line in handle:
                if line.startswith("VmHWM:"):
                    peak = int(line.split()[1])
                    break
    except OSError:
        pass
    if peak is None:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    with open(os.environ["HWM_OUT"], "w") as out:
        out.write(str(peak))
atexit.register(_report)
mode = sys.argv[1]
if mode == "probe":
    code = os.environ["HWM_CODE"]
    sys.argv = ["-c", "journal", sys.argv[2]]
    exec(compile(code, "<source_probe>", "exec"), {"__name__": "__main__"})
else:
    exec(compile(sys.argv[2], "<child>", "exec"), {"__name__": "__main__"})
"""


def _spawn_measured(mode, arg, **kwargs):
    """Run a child; return (returncode, stdout, peak_kib) for exactly that child.

    wait4 / RUSAGE_* ru_maxrss are NOT usable: fork copies the parent's (~205 MiB pytest)
    RSS high-water mark into the child before exec. Only /proc/self/status VmHWM read inside
    the post-exec child reflects the child's own mm. It is written to a dedicated temp file
    so the child's stdout/stderr stay untouched.
    """
    env = dict(kwargs.pop("env", None) or os.environ)
    with tempfile.TemporaryDirectory() as tmp:
        hwm_file = Path(tmp) / "hwm"
        env["HWM_OUT"] = str(hwm_file)
        if mode == "probe":
            env["HWM_CODE"] = artifacts.SOURCE_PROBE
        done = subprocess.run([sys.executable, "-c", _HWM_WRAPPER, mode, arg],
                              capture_output=True, text=True, env=env, timeout=900, **kwargs)
        peak = int(hwm_file.read_text()) if hwm_file.exists() else 0
    return done.returncode, done.stdout, peak


def _run_probe(path):
    repo = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(repo)}
    rc, stdout, peak_kib = _spawn_measured("probe", str(path), env=env, cwd=repo)
    assert rc == 0, stdout
    return json.loads(stdout.strip().splitlines()[-1]), peak_kib


_TOUCH = "b = bytearray({n}*1024*1024); b[::4096] = b'x' * len(b[::4096])"


def test_run_probe_peak_rss_measures_child_only_not_inherited_parent_rss():
    # (a) a genuinely large child is measured as large, without any sleep.
    rc, _, big = _spawn_measured("code", _TOUCH.format(n=300))
    assert rc == 0 and big > 250 * 1024
    # (b) a small child spawned from an intermediate >220 MiB parent is not polluted by it.
    # Measure the small grandchild via the same wrapper, launched from the heavy parent.
    inner = (_TOUCH.format(n=220) + "\nimport subprocess, sys, os\n"
             "sys.exit(subprocess.run([sys.executable, '-c', " + repr(_HWM_WRAPPER) + ", 'code', 'pass'],"
             " env=os.environ).returncode)")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "small"
        env = {**os.environ, "HWM_OUT": str(out)}
        done = subprocess.run([sys.executable, "-c", inner], env=env, capture_output=True,
                              text=True, timeout=900)
        assert done.returncode == 0, done.stderr
        small = int(out.read_text())
    assert 0 < small < 200 * 1024


def _legacy_identity(raw: bytes):
    """The previous probe's whole-file algorithm, kept as the compatibility oracle."""
    from services.source_ingestion import requirement_state as m
    values = m._market_snapshots_from_lines(raw.decode("utf-8").splitlines(), path=Path("journal"))
    rows = sorted((s.to_dict() for s in values.values()), key=lambda s: (s["symbol"], s.get("dataset", "tw_price_daily")))
    return (hashlib.sha256(raw).hexdigest(), len(raw),
            hashlib.sha256(m._canonical_json({"snapshots": rows}).encode()).hexdigest())


def test_source_probe_streaming_matches_legacy_identity(tmp_path):
    from services.source_ingestion.requirement_state import market_snapshot_writer_samples
    samples = market_snapshot_writer_samples()
    raw = "".join(samples.values()).encode()
    journal = tmp_path / "j.jsonl"
    journal.write_bytes(raw)
    result, _ = _run_probe(journal)
    assert result["ok"] is True
    assert (result["journal_sha256"], result["journal_size"], result["projection_sha256"]) == _legacy_identity(raw)


def test_source_probe_qualifies_journal_over_old_bound_with_bounded_memory(tmp_path):
    from services.source_ingestion.requirement_state import market_snapshot_writer_samples
    line = market_snapshot_writer_samples()["official_daily"].encode()
    journal = tmp_path / "big.jsonl"
    target = 256 * 1024 * 1024 + 1
    with journal.open("wb") as handle:
        chunk = line * 4096
        written = 0
        while written < target:
            handle.write(chunk)
            written += len(chunk)
    assert journal.stat().st_size > 256 * 1024 * 1024
    result, peak_kib = _run_probe(journal)
    assert result["ok"] is True, result
    assert result["journal_size"] == journal.stat().st_size
    assert peak_kib < 200 * 1024  # whole-file read would exceed the journal size alone
    h = hashlib.sha256()
    with journal.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            h.update(block)
    assert result["journal_sha256"] == h.hexdigest()


def test_source_probe_journal_over_new_bound_has_named_reason(tmp_path):
    journal = tmp_path / "huge.jsonl"
    with journal.open("wb") as handle:
        handle.truncate(artifacts.SOURCE_JOURNAL_MAX_BYTES + 1)  # sparse
    result, _ = _run_probe(journal)
    assert result["ok"] is False and result["reason"] == "journal_too_large"
    assert artifacts.SourceCompatibilityError(result["reason"]).reason == "journal_too_large"


def test_source_journal_bound_is_documented_and_consistent():
    assert artifacts.SOURCE_JOURNAL_MAX_BYTES >= 2 * 1024 ** 3
    assert str(artifacts.SOURCE_JOURNAL_MAX_BYTES) in artifacts.SOURCE_PROBE
    assert "256 * 1024 * 1024" not in artifacts.SOURCE_PROBE


def _proof_stack(stack_case, size):
    stack = copy.deepcopy(stack_case[4])
    row = stack["services"][artifacts.API_SERVICE]
    row["source_snapshot"] = {"codec_sha256": "1" * 64, "journal_sha256": "2" * 64,
                              "journal_size": size, "projection_sha256": "3" * 64}
    return stack


@pytest.mark.parametrize("size", [0, 256 * 1024 * 1024, 390702732, 2 * 1024 ** 3])
def test_baseline_proof_sizes_old_and_new_validate_unchanged(stack_case, size):
    # Shape is unchanged; sizes <= 256 MiB are what the previous script accepts too.
    artifacts.validate_stack(_proof_stack(stack_case, size))


def test_baseline_proof_over_new_bound_rejected(stack_case):
    with pytest.raises(artifacts.ArtifactError):
        artifacts.validate_stack(_proof_stack(stack_case, artifacts.SOURCE_JOURNAL_MAX_BYTES + 1))


# --- DEV-RELEASE-PROBE-LOCK-WAIT-AND-REASONS-20261115 ---------------------------------

_LEGACY_LOCK = "fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)"


def _legacy_probe():
    """Probe as it was before this task: one non-blocking lock attempt, generic reasons."""
    code = artifacts.SOURCE_PROBE
    start = code.index("            deadline = time.monotonic()")
    end = code.index("            before = os.fstat")
    code = code[:start] + "            " + _LEGACY_LOCK + "\n" + code[end:]
    code = code.replace('reason = "probe_killed" if isinstance(error, MemoryError) else next(', "reason = next(")
    code = code.replace('("lock wait timed out", "lock_wait_timeout"), ("line too long", "line_too_long"),', "")
    return code


def _run_code(code, journal, timeout=60):
    repo = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(repo)}
    done = subprocess.run([sys.executable, "-c", code, "journal", str(journal)],
                          capture_output=True, text=True, env=env, cwd=repo, timeout=timeout)
    return json.loads(done.stdout.strip().splitlines()[-1])


def _sample_journal(tmp_path):
    from services.source_ingestion.requirement_state import market_snapshot_writer_samples
    journal = tmp_path / "j.jsonl"
    journal.write_text(market_snapshot_writer_samples()["official_daily"])
    return journal


def _hold_exclusive(journal, seconds):
    holder = subprocess.Popen([sys.executable, "-c", (
        "import fcntl,sys,time\nf=open(sys.argv[1],'rb')\nfcntl.flock(f.fileno(),fcntl.LOCK_EX)\n"
        "print('held',flush=True)\ntime.sleep(float(sys.argv[2]))"), str(journal), str(seconds)],
        stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline().strip() == "held"
    return holder


def test_reproduce_legacy_lock_contention_is_generic_reader_rejected(tmp_path):
    journal = _sample_journal(tmp_path)
    holder = _hold_exclusive(journal, 3)
    try:
        legacy = _run_code(_legacy_probe(), journal)
    finally:
        holder.wait()
    assert legacy["ok"] is False and legacy["reason"] == "reader_rejected"


def test_reproduce_legacy_memory_exhaustion_is_generic_reader_rejected(tmp_path):
    journal = _sample_journal(tmp_path)
    boom = "digest = projection(stream_lines())"
    for code, expected in ((_legacy_probe(), "reader_rejected"), (artifacts.SOURCE_PROBE, "probe_killed")):
        result = _run_code(code.replace(boom, "raise MemoryError()"), journal)
        assert result["ok"] is False and result["reason"] == expected


def test_probe_waits_for_shared_lock_then_qualifies(tmp_path):
    journal = _sample_journal(tmp_path)
    holder = _hold_exclusive(journal, 1.5)
    try:
        result = _run_code(artifacts.SOURCE_PROBE, journal)
    finally:
        holder.wait()
    assert result["ok"] is True


def test_probe_lock_wait_bound_gives_distinct_reason(tmp_path):
    journal = _sample_journal(tmp_path)
    code = artifacts.SOURCE_PROBE.replace(
        f"time.monotonic() + {artifacts.SOURCE_JOURNAL_LOCK_WAIT_SECONDS}", "time.monotonic() + 0.3")
    assert code != artifacts.SOURCE_PROBE
    holder = _hold_exclusive(journal, 3)
    try:
        result = _run_code(code, journal)
    finally:
        holder.terminate()
        holder.wait()
    assert result == {"ok": False, "codec_sha256": result["codec_sha256"], "reason": "lock_wait_timeout", "line": None}
    assert artifacts.SOURCE_JOURNAL_LOCK_WAIT_SECONDS < 300


def test_probe_line_too_long_gives_distinct_reason(tmp_path):
    journal = tmp_path / "long.jsonl"
    journal.write_bytes(b"x" * 64)
    code = artifacts.SOURCE_PROBE.replace(str(artifacts.SOURCE_JOURNAL_MAX_LINE_BYTES), "32")
    result = _run_code(code, journal)
    assert result["ok"] is False and result["reason"] == "line_too_long"


class _ProbeDocker:
    def __init__(self, exc=None, out=""):
        self.exc, self.out = exc, out

    def call(self, *args, **kwargs):
        if self.exc is not None:
            raise artifacts.ArtifactError("Docker artifact operation failed") from self.exc
        return self.out


def _probe_reason(docker):
    with pytest.raises(artifacts.SourceCompatibilityError) as caught:
        artifacts.source_probe(docker=docker, image_id="sha256:" + "a" * 64, mode="codec", check_lease=lambda: None)
    return caught.value.reason


def test_source_probe_transport_failures_have_distinct_reasons():
    assert _probe_reason(_ProbeDocker(subprocess.TimeoutExpired(["docker"], 300))) == "probe_timeout"
    assert _probe_reason(_ProbeDocker(subprocess.CalledProcessError(137, ["docker"]))) == "probe_killed"
    assert _probe_reason(_ProbeDocker(subprocess.CalledProcessError(1, ["docker"]))) == "unavailable"
    assert _probe_reason(_ProbeDocker(out="")) == "probe_no_output"
    for reason in ("lock_wait_timeout", "line_too_long"):
        out = json.dumps({"ok": False, "reason": reason, "line": None})
        assert _probe_reason(_ProbeDocker(out=out)) == reason


@pytest.mark.parametrize("reason", ["lock_wait_timeout", "journal_too_large", "line_too_long",
                                    "probe_timeout", "probe_killed", "probe_no_output"])
def test_new_reasons_reach_failure_summary_through_remote_record(reason):
    record = artifacts.failure_record(artifacts.SourceCompatibilityError(reason), "restore")
    assert record["source_compatibility"] == {"reason": reason, "line": None}
    assert artifacts.remote_failure_record(json.dumps(record).encode()) == record


def test_persisted_source_snapshot_proof_keys_unchanged(stack_case):
    # Proof is exactly the four keys; the previous controller validated the same shape.
    stack = _proof_stack(stack_case, 1234)
    artifacts.validate_stack(stack)
    assert set(stack["services"][artifacts.API_SERVICE]["source_snapshot"]) == {
        "codec_sha256", "journal_sha256", "journal_size", "projection_sha256"}
    extra = copy.deepcopy(stack)
    extra["services"][artifacts.API_SERVICE]["source_snapshot"]["probe_seconds"] = 1
    with pytest.raises(artifacts.ArtifactError):
        artifacts.validate_stack(extra)


def test_previous_and_new_probe_emit_identical_proof_both_directions(tmp_path):
    journal = _sample_journal(tmp_path)
    old, new = _run_code(_legacy_probe(), journal), _run_code(artifacts.SOURCE_PROBE, journal)
    assert old == new and old["ok"] is True
    proof = {k: new[k] for k in ("codec_sha256", "journal_sha256", "journal_size", "projection_sha256")}
    # New baseline proof validates under the unchanged exact four key check, and the
    # previous probe reproduces the same proof from the same journal (reverse direction).
    assert proof == {k: old[k] for k in proof}


# --- DEV-RELEASE-ARTIFACTS-SOURCE-PROBE-RESILIENCE-20261116 ---------------------------

def test_source_probe_runs_with_2048m_memory_bound(stack_case):
    _, docker, _, _, stack, _, _ = stack_case
    retained = stack["services"][artifacts.API_SERVICE]["image_id"]
    writer = _sid("f", 89)
    docker.calls.clear()
    artifacts.qualify_source_writer(docker=docker, retained_image=retained,
                                    writer_image=writer, check_lease=lambda: None)
    run_calls = [call for call in docker.calls if call[0] == "run"]
    assert len(run_calls) >= 5
    for call in run_calls:
        mem_idx = call.index("--memory")
        assert call[mem_idx + 1] == "2048m"
        assert "512m" not in call


def test_qualify_source_writer_retries_on_mid_probe_append_and_succeeds(stack_case):
    from services.source_ingestion.requirement_state import market_snapshot_writer_samples
    _, docker, _, _, stack, _, _ = stack_case
    samples = market_snapshot_writer_samples()
    retained = stack["services"][artifacts.API_SERVICE]["image_id"]
    writer = _sid("f", 90)
    docker.source_journal.write_text(samples["official_daily"])
    original_call = docker.call
    journal_probes = []

    def append_between_first_two_probes(*args):
        result = original_call(*args)
        if args[0] == "run" and args[-2] == "journal":
            journal_probes.append(args[args.index("--entrypoint") + 2])
            if len(journal_probes) in (1, 3):
                with docker.source_journal.open("a", encoding="utf-8") as handle:
                    handle.write(samples["collector_close"])
        return result

    docker.call = append_between_first_two_probes
    proof = artifacts.qualify_source_writer(docker=docker, retained_image=retained,
                                            writer_image=writer, check_lease=lambda: None)
    assert journal_probes == [retained, writer, retained, writer, retained, writer]
    expected_bytes = docker.source_journal.read_bytes()
    assert proof["retained"]["journal_size"] == proof["writer"]["journal_size"] == len(expected_bytes)
    assert proof["retained"]["journal_sha256"] == proof["writer"]["journal_sha256"] == hashlib.sha256(expected_bytes).hexdigest()
    assert proof["retained"]["projection_sha256"] == proof["writer"]["projection_sha256"]


def test_qualify_source_writer_fails_closed_after_three_append_disagreements(stack_case):
    from services.source_ingestion.requirement_state import market_snapshot_writer_samples
    _, docker, _, _, stack, _, _ = stack_case
    samples = market_snapshot_writer_samples()
    retained = stack["services"][artifacts.API_SERVICE]["image_id"]
    writer = _sid("f", 91)
    docker.source_journal.write_text(samples["official_daily"])
    original_call = docker.call
    journal_probes = []

    def append_after_every_retained_probe(*args):
        result = original_call(*args)
        if args[0] == "run" and args[-2] == "journal":
            journal_probes.append(args[args.index("--entrypoint") + 2])
            if len(journal_probes) in (1, 3, 5):
                with docker.source_journal.open("a", encoding="utf-8") as handle:
                    handle.write(samples["collector_close"])
        return result

    docker.call = append_after_every_retained_probe
    with pytest.raises(artifacts.StackError, match="^Source readers disagree on journal identity$") as caught:
        artifacts.qualify_source_writer(docker=docker, retained_image=retained,
                                        writer_image=writer, check_lease=lambda: None)
    assert caught.value.services == (artifacts.API_SERVICE,)
    assert journal_probes == [retained, writer] * 3


def test_qualify_source_writer_projection_mismatch_on_equal_journal_fails_closed_without_retry(stack_case, monkeypatch):
    _, docker, _, _, stack, _, _ = stack_case
    retained = stack["services"][artifacts.API_SERVICE]["image_id"]
    writer = _sid("f", 92)
    calls = []

    def fake_qualify_source_reader(*, docker, image_id, check_lease):
        calls.append(image_id)
        return {
            "codec_sha256": "1" * 64,
            "journal_sha256": "2" * 64,
            "journal_size": 4096,
            "projection_sha256": "3" * 64 if image_id == retained else "4" * 64,
        }

    monkeypatch.setattr(artifacts, "qualify_source_reader", fake_qualify_source_reader)
    with pytest.raises(artifacts.StackError, match="^Source readers disagree on journal identity$") as caught:
        artifacts.qualify_source_writer(docker=docker, retained_image=retained,
                                        writer_image=writer, check_lease=lambda: None)
    assert caught.value.services == (artifacts.API_SERVICE,)
    assert calls == [retained, writer]


# --- never-started replacement container (interrupted Compose recreate) ---------

class LeftoverDocker:
    """One service ('worker') with arbitrary containers; records removals."""

    ZERO = artifacts.NEVER_STARTED

    def __init__(self, containers):
        self.containers = containers   # cid -> dict(status, started_at, exit_code)
        self.removed = []
        self.image = _sid("d", 1)

    def call(self, *args, **kwargs):
        if args[0] == "ps":
            return "".join(cid + "\n" for cid in self.containers)
        if args[0] == "inspect" and args[2] == artifacts.STACK_FORMAT:
            row = self.containers[args[-1]]
            return json.dumps({"service": "worker", "oneoff": "False", "container_number": "1", "image_id": self.image,
                               "status": row["status"], "exit_code": row.get("exit_code", 0),
                               "started_at": row["started_at"], "health_test": ["CMD", "true"],
                               "health": "healthy" if row["status"] == "running" else None})
        if args[0] == "inspect" and args[2] == artifacts.CONTAINER_FORMAT:
            row = self.containers[args[-1]]
            return json.dumps({"image_id": self.image, "status": row["status"], "health": "healthy"})
        if args[0] == "inspect" and args[2] == artifacts.STACK_ENV_FORMAT:
            return json.dumps("GIT_SHA=" + SOURCE) + "\n"
        if args[:2] == ("image", "inspect"):
            return json.dumps({"id": self.image, "revision": SOURCE, "repo_digests": None})
        if args[0] == "tag":
            return ""
        if args[0] == "rm":
            assert args[1] == "--force"
            self.removed.append(args[2])
            del self.containers[args[2]]
            return ""
        raise AssertionError(args)


STARTED = "2026-11-18T09:54:05.000000000Z"
OLD, NEW = "a" * 12, "b" * 12


def _two(old, new):
    return LeftoverDocker({OLD: old, NEW: new})


def test_capture_removes_never_started_leftover_and_lists_it(capsys):
    docker = _two({"status": "running", "started_at": STARTED},
                  {"status": "created", "started_at": LeftoverDocker.ZERO})
    stack = artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lambda: None)
    assert docker.removed == [NEW] and list(docker.containers) == [OLD]
    assert stack["services"]["worker"]["state"] == "running"
    assert f"removed never-started container {NEW} of service worker" in capsys.readouterr().out


def test_capture_still_fails_for_two_started_containers():
    docker = _two({"status": "running", "started_at": STARTED},
                  {"status": "exited", "started_at": STARTED, "exit_code": 1})
    with pytest.raises(artifacts.StackError, match="worker: expected exactly one") as caught:
        artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lambda: None)
    assert caught.value.services == ("worker",) and docker.removed == []


def test_lone_never_started_container_is_kept():
    docker = LeftoverDocker({NEW: {"status": "created", "started_at": LeftoverDocker.ZERO}})
    rows = artifacts._stack_rows(docker)
    assert artifacts._drop_never_started(docker, rows) == [] and docker.removed == []


def test_removal_never_touches_a_started_container():
    docker = _two({"status": "running", "started_at": STARTED},
                  {"status": "created", "started_at": STARTED})
    with pytest.raises(artifacts.StackError):
        artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lambda: None)
    assert docker.removed == []


def test_current_handles_the_same_leftover():
    docker = _two({"status": "running", "started_at": STARTED},
                  {"status": "created", "started_at": LeftoverDocker.ZERO})
    assert artifacts._current(docker, "worker", require_healthy=False)["image_id"] == docker.image
    assert docker.removed == [NEW]
    both = _two({"status": "running", "started_at": STARTED}, {"status": "running", "started_at": STARTED})
    with pytest.raises(artifacts.StackError) as caught:
        artifacts._current(both, "worker")
    assert caught.value.services == ("worker",)


def test_failure_record_names_services_without_exception_text():
    error = artifacts.StackError("worker: secret-detail", ["worker"])
    row = artifacts.failure_record(error, "capture")
    assert row["services"] == ["worker"] and "secret-detail" not in json.dumps(row)
    assert artifacts.remote_failure_record(json.dumps(row).encode()) == row
    bad = {**row, "services": ["bad name!"]}
    assert artifacts.remote_failure_record(json.dumps(bad).encode()) is None
    assert "services" not in artifacts.failure_record(artifacts.ArtifactError("x"), "capture")


def test_replay_1123_docker_error_on_restore_and_oom_service_ends_named_not_mixed(stack_case):
    """Candidate failed; the BFF restore group hits a Docker error; a second service OOMs."""
    _, docker, _, _, _, _, baseline = stack_case
    docker.mutate_to_candidate()
    docker.wait_fails = True
    docker.unhealthy.add("svc-20")
    docker.oom.add("svc-20")
    result, _ = restore_stack(stack_case, readback_seconds=60)
    assert result["residual_unhealthy"] == {"svc-20": "oom_killed"}
    assert result["verdict"] == "restored; svc-20 unhealthy: oom_killed"
    assert set(SEALED) <= set(result["restore_wait_failed"])
    # Every other service is on its recorded image: no silent mixed stack.
    assert all(docker.containers[s]["image_id"] == baseline[s]["image_id"] for s in docker.names)
    assert docker.containers["candidate-only"]["status"] == "exited"


def test_wait_failure_with_wrong_or_missing_image_still_fails_hard(stack_case):
    _, docker, _, _, _, _, _ = stack_case
    docker.mutate_to_candidate()
    docker.wait_fails = True
    docker.stuck.add("svc-20")
    with pytest.raises(artifacts.StackMixedError) as error:
        restore_stack(stack_case, readback_seconds=60)
    assert error.value.services == ("svc-20",)


def test_non_wait_compose_failure_is_not_tolerated(stack_case):
    _, docker, _, _, _, _, _ = stack_case
    docker.mutate_to_candidate()
    original = docker.call

    def failing(*args, **kwargs):
        if args[0] == "compose" and "--wait" not in args and "up" in args and "--force-recreate" in args:
            raise artifacts.ArtifactError("Docker artifact operation failed")
        return original(*args, **kwargs)
    docker.call = failing
    with pytest.raises(artifacts.ArtifactError):
        restore_stack(stack_case, readback_seconds=60)


def test_failure_record_carries_bounded_redacted_docker_stderr():
    secret = "A" * 64
    stderr = ("Error response from daemon: write /var/lib/docker/x: no space left\n"
              f"PANTHEON_TOKEN=hunter2 ghp_{secret} Bearer abc.def " + "x" * 9000)
    cause = subprocess.CalledProcessError(
        1, ["docker", "--host", "unix:///var/run/docker.sock", "image", "load", "--input", "/root/images/" + "ab" * 8 + ".tar"],
        stderr=stderr)
    try:
        raise artifacts.ArtifactError("Docker artifact operation failed") from cause
    except artifacts.ArtifactError as error:
        record = artifacts.failure_record(error, "restore")
    docker = record["docker"]
    assert docker["operation"] == "image load" and docker["image"] == "ab" * 8 + ".tar"
    assert "no space left" in docker["stderr"] or len(docker["stderr"]) <= artifacts.DOCKER_STDERR_LIMIT
    assert len(docker["stderr"]) <= artifacts.DOCKER_STDERR_LIMIT
    for leaked in ("hunter2", secret, "abc.def"):
        assert leaked not in docker["stderr"]
    assert artifacts.remote_failure_record(json.dumps(record).encode()) == record


def test_failure_record_names_image_reference_and_rejects_forged_docker_detail():
    image = "sha256:" + "c" * 64
    cause = subprocess.CalledProcessError(1, ["docker", "tag", image, "pantheon-operator-bff"], stderr="boom")
    try:
        raise artifacts.ArtifactError("x") from cause
    except artifacts.ArtifactError as error:
        record = artifacts.failure_record(error, "restore")
    assert record["docker"] == {"operation": "tag", "image": image, "stderr": "boom"}
    forged = {**record, "docker": {**record["docker"], "stderr": "x" * 5000}}
    assert artifacts.remote_failure_record(json.dumps(forged).encode()) is None
    assert "docker" not in artifacts.failure_record(artifacts.ArtifactError("plain"), "restore")


@pytest.mark.parametrize('health,expected', [
    ({}, 300),
    ({'start_period': '420s', 'interval': '30s', 'retries': 3, 'timeout': '10s'}, 640),
    ({'start_period': '12m', 'interval': '60s', 'retries': 9, 'timeout': '30s'}, 900),
    ({'start_period': '1m30.5s', 'interval': '500ms', 'retries': 4, 'timeout': '250ms'}, 300),
    ({'disable': True, 'start_period': '2h'}, 300),
])
def test_restore_up_deadline_uses_selected_health_budget_and_cap(health, expected):
    model = {'services': {'selected': {'healthcheck': health},
                          'unselected': {'healthcheck': {'start_period': '24h'}}}}
    assert artifacts.restore_up_deadline(model, ['selected']) == expected
    model['services']['other'] = {'healthcheck': {'start_period': '500s'}}
    assert artifacts.restore_up_deadline(model, ['selected', 'other']) == max(expected, 740)


@pytest.mark.parametrize('bad', ['secret-value', '-1s', None, True, float('nan')])
def test_restore_deadline_rejects_invalid_duration(bad):
    with pytest.raises(artifacts.ArtifactError):
        artifacts.restore_up_deadline({'services': {'svc': {'healthcheck': {'interval': bad}}}}, ['svc'])


@pytest.mark.parametrize('group', ['trio', 'running', 'completed'])
@pytest.mark.parametrize('failure', ['timeout', 'exit'])
def test_failed_restore_up_repoints_all_names_and_reads_back(stack_case, monkeypatch, capsys, group, failure):
    _, docker, _, _, stack, _, _ = stack_case
    docker.mutate_to_candidate()
    original_call = docker.call
    selected_calls = []
    readbacks = []
    original_readback = artifacts.readback_stack

    def readback(*args, **kwargs):
        readbacks.append(True)
        return original_readback(*args, **kwargs)

    def call(*args, **kwargs):
        if args[0] == 'compose' and 'config' in args:
            model = json.loads(original_call(*args, **kwargs))
            for name in model['services']:
                model['services'][name]['healthcheck'] = {
                    'start_period': '420s', 'interval': '30s', 'retries': 3, 'timeout': '10s'}
            return json.dumps(model)
        if args[0] != 'compose' or 'up' not in args:
            return original_call(*args, **kwargs)
        operation, names = artifacts.docker_call_identity(args)
        assert operation == 'compose up'
        assert kwargs['timeout_seconds'] == 640
        selected_calls.append(names)
        target = (('operator-bff' in names) if group == 'trio' else
                  (ONE_SHOT in names) if group == 'completed' else ('source-ingest' in names))
        result = original_call(*args, **kwargs)
        if target:
            # The CLI already changed images but left multiple services created.
            broken = [] if group == 'trio' and failure == 'exit' else [n for n in names if n != ONE_SHOT][:2]
            for name in broken:
                docker.containers[name].update(status='created', health=None)
            error = artifacts.DockerOperationError('Docker artifact operation failed', args, 641, 640)
            if failure == 'exit':
                raise error from subprocess.CalledProcessError(1, ['docker', *args], stderr='fixture unhealthy')
            raise error
        return result

    monkeypatch.setattr(docker, 'call', call)
    monkeypatch.setattr(artifacts, 'readback_stack', readback)
    # Preserve the established --wait health-exit tolerance for the sealed trio.
    if group == 'trio' and failure == 'exit':
        result, _ = restore_stack(stack_case, readback_seconds=0)
        assert result['restore_wait_failed'] == sorted(SEALED)
    else:
        with pytest.raises(artifacts.StackError) as caught:
            restore_stack(stack_case, readback_seconds=0)
        record = artifacts.failure_record(caught.value, 'restore')
        assert record['exit_code'] != 0
        assert record['restore_compose_failures'][0]['docker_call']['elapsed_seconds'] == 641
        assert record['restore_compose_failures'][0]['docker_call']['operation'] == 'compose up'
        assert record['restore_compose_failures'][0]['docker_call']['deadline_seconds'] == 640
        created = {name for name, row in docker.containers.items() if row['status'] == 'created'}
        assert created <= set(record.get('services', []))
        assert artifacts.remote_failure_record(json.dumps(record).encode()) == record
    assert len(selected_calls) == 3
    assert readbacks == [True]
    for name, row in stack['services'].items():
        assert docker.tags['pantheon-' + name] == row['image_id']
    assert capsys.readouterr().out == '', 'stdout remains one final readback document in the driver'
    config_calls = [c for c in docker.calls if c[0] == 'compose' and 'config' in c and c.count('-f') == 2]
    assert len(config_calls) == 3, 'each up renders its base and actual image override'


@pytest.mark.parametrize('bad', [
    {'operation': ['compose up']}, {'services': ['bad/name']},
    {'elapsed_seconds': float('nan')}, {'elapsed_seconds': -1},
    {'deadline_seconds': 901}, {'unexpected': 'secret'},
])
def test_remote_failure_rejects_invalid_new_call_metadata(bad):
    error = artifacts.DockerOperationError('private exception text', ('compose', 'up', 'svc'), 301, 300)
    record = artifacts.failure_record(error, 'restore')
    record['docker_call'].update(bad)
    assert artifacts.remote_failure_record(json.dumps(record).encode()) is None


@pytest.mark.parametrize('failure', ['guard', 'image'])
def test_restore_never_defers_guard_or_non_compose_failures(stack_case, monkeypatch, failure):
    _, docker, _, _, _, _, _ = stack_case
    docker.mutate_to_candidate()
    docker.calls.clear()  # exclude baseline capture's existing protection tags
    original_call = docker.call
    readbacks = []
    def call(*args, **kwargs):
        if failure == 'guard' and args[0] == 'compose' and 'up' in args:
            raise artifacts.ArtifactError('fixture guard cancellation')
        if failure == 'image' and args[0] == 'tag':
            raise artifacts.DockerOperationError('fixture tag failure', args, 301, 300)
        return original_call(*args, **kwargs)
    monkeypatch.setattr(docker, 'call', call)
    monkeypatch.setattr(artifacts, 'readback_stack', lambda *args, **kwargs: readbacks.append(True))
    with pytest.raises(artifacts.ArtifactError):
        restore_stack(stack_case)
    assert readbacks == []
    if failure == 'guard':
        assert not any(c[0] == 'tag' for c in docker.calls)


def test_multiple_failed_ups_keep_all_diagnostics_and_wrong_image_is_hard(stack_case, monkeypatch):
    _, docker, _, _, stack, _, _ = stack_case
    docker.mutate_to_candidate()
    original = docker.call
    failed_names = []
    def call(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[0] == 'compose' and 'up' in args:
            _, names = artifacts.docker_call_identity(args)
            failed_names.append(names)
            error = artifacts.DockerOperationError('fixture timeout', args, 301, 300)
            if '--wait' in args:
                raise error from subprocess.CalledProcessError(1, ['docker', *args], stderr='unhealthy')
            if ONE_SHOT in names:
                docker.containers[ONE_SHOT]['image_id'] = 'sha256:' + 'f' * 64
                docker.containers['svc-03']['status'] = 'created'
            raise error
        return result
    monkeypatch.setattr(docker, 'call', call)
    with pytest.raises(artifacts.StackMixedError) as caught:
        restore_stack(stack_case, readback_seconds=0)
    record = artifacts.failure_record(caught.value, 'restore')
    assert set(record['services']) == {ONE_SHOT, 'svc-03'}
    assert [row['docker_call']['services'] for row in record['restore_compose_failures']] == failed_names
    assert len(failed_names) == 3
    assert artifacts.remote_failure_record(json.dumps(record).encode()) == record
    assert all(docker.tags['pantheon-' + s] == row['image_id'] for s, row in stack['services'].items())


class LabelledDocker(LeftoverDocker):
    """Containers of one service with explicit oneoff / container-number labels."""

    def __init__(self, labels):
        super().__init__({cid: {"status": "running", "started_at": STARTED} for cid in labels})
        self.labels = labels

    def call(self, *args, **kwargs):
        if args[0] == "inspect" and args[2] == artifacts.STACK_FORMAT:
            row = json.loads(super().call(*args, **kwargs))
            oneoff, number = self.labels[args[-1]]
            row.update(oneoff=oneoff, container_number=number, name="/" + args[-1] + "-activity",
                       image="worker:img")
            return json.dumps(row)
        return super().call(*args, **kwargs)


def test_docker_run_container_with_inherited_labels_is_ignored_and_listed(capsys):
    docker = LabelledDocker({OLD: ("False", "1"), NEW: ("", "")})
    stack = artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lambda: None)
    assert stack["services"]["worker"]["state"] == "running" and docker.removed == []
    out = capsys.readouterr().out
    assert out.count(f"ignored container {NEW}-activity service worker image worker:img") == 1
    assert "no container-number" not in out or "oneoff label is not False" in out


def test_compose_run_one_off_is_ignored():
    docker = LabelledDocker({OLD: ("False", "1"), NEW: ("True", "1")})
    stack = artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lambda: None)
    assert stack["services"]["worker"]["state"] == "running"


def test_oneoff_false_without_container_number_is_ignored():
    docker = LabelledDocker({OLD: ("False", "1"), NEW: ("False", "")})
    artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lambda: None)


def test_two_real_compose_containers_still_raise():
    docker = LabelledDocker({OLD: ("False", "1"), NEW: ("False", "2")})
    with pytest.raises(artifacts.StackError, match="worker: expected exactly one"):
        artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lambda: None)


# --- Restore compose-up deadline reads the services it starts (DEV-RESTORE-UP-DEADLINE-PROFILES-20261210) ---

# The running group of Root 48490847004 (job 148989080037), which timed out at the 300 s floor.
ROOT_48490847004_RUNNING = (
    "alpha-replication-worker", "broker", "capital", "consultation-svc", "deployment",
    "deployment-outbox-consumer", "dev-paper-principal-issuer", "evaluation", "evolution",
    "evolution-daily-sweep-scheduler", "evolution-dispatch-worker", "evolution-threshold-sweep-producer",
    "feedback", "governance", "hindsight", "incidents", "learning-feedback-bridge", "lineage-read", "memory",
    "memory-index-postgres", "monitor-agent", "openclaw-gateway", "openclaw-gateway-adapter", "optimizer-svc",
    "paper-fleet-reconciler", "paper-signal-producer", "persona", "persona-evaluator-agent",
    "policy-learning-shadow-eval-scheduler", "policy-learning-svc", "postmortems", "promotion",
    "reconciliation-drift-consumer", "reconciliation-drift-incident-listener", "reconciliation-drift-scheduler",
    "reconciliation-drift-svc", "registry", "research-orchestrator-svc", "research-worker-gateway-compute-svc",
    "research-worker-gateway-svc", "router", "runtime-manager", "search-index-scheduler", "search-svc",
    "source-ingest", "source-ingest-scheduler", "strategy-distillation-worker", "telemetry",
    "training-session-preview-worker", "training-session-svc", "web-channel"
)
REPOSITORY_COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.yml"


class RealComposeConfigDocker(StackDocker):
    """StackDocker whose "compose ... config" is the real Docker Compose, run as the driver does."""

    def __init__(self):
        super().__init__()
        self.deadlines = {}

    def call(self, *args, **kwargs):
        if args[0] == "compose" and "config" in args:
            self.calls.append(args)
            env = {**os.environ, "COMPOSE_PROFILES": ""}   # the driver sets this before restore
            return subprocess.run(["docker", *args], capture_output=True, text=True, check=True, env=env).stdout
        if args[0] == "compose" and "up" in args:
            names = tuple(sorted(n for n in args[args.index("up") + 1:] if n in self.containers))
            self.deadlines[names] = kwargs.get("timeout_seconds")
        return super().call(*args, **kwargs)


def _docker_compose_present():
    return shutil.which("docker") is not None and subprocess.run(
        ["docker", "compose", "version"], capture_output=True).returncode == 0


def test_restore_up_deadline_reads_the_repository_compose_with_empty_profiles(tmp_path, monkeypatch):
    # Probed lazily: importing this module must not run docker.
    if not _docker_compose_present():
        pytest.skip("docker compose command is absent")
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "STACK_SIZE", len(SEALED) + len(ROOT_48490847004_RUNNING) + 1)
    monkeypatch.setattr(module, "OTHERS", ROOT_48490847004_RUNNING)
    monkeypatch.setattr(module, "ONE_SHOT", "source-ingest-controller-migrate")
    root = tmp_path / "archives"
    root.mkdir(mode=0o700)
    docker = RealComposeConfigDocker()
    lease = lambda: None
    bundle = artifacts.capture_images(docker=docker, archive_root=root, source_sha=SOURCE, check_lease=lease)
    stack = artifacts.capture_stack(docker=docker, source_sha=SOURCE, check_lease=lease)
    docker.mutate_to_candidate()
    raw = artifacts.manifest_bytes(bundle)
    clock = Clock()
    artifacts.restore_images(
        raw, expected_sha256=hashlib.sha256(raw).hexdigest(), expected_source_sha=SOURCE, archive_root=root,
        compose_files=((REPOSITORY_COMPOSE, hashlib.sha256(REPOSITORY_COMPOSE.read_bytes()).hexdigest()),),
        docker=docker, check_lease=lease, environment="dev", stack=stack,
        sleep=clock.sleep, monotonic=clock.monotonic)
    running = docker.deadlines[tuple(sorted(ROOT_48490847004_RUNNING))]
    assert 300 < running <= 900
    assert all(300 <= seconds <= 900 for seconds in docker.deadlines.values())
    # The compose up command itself still names the same services and adds no profile.
    ups = [c for c in docker.calls if c[0] == "compose" and "up" in c]
    assert ups and all("--profile" not in c for c in ups)


def test_restore_up_deadline_names_services_missing_from_the_rendered_config():
    model = {"services": {"present": {"healthcheck": {"start_period": "500s"}}}}
    with pytest.raises(artifacts.StackError, match="omits services to start: absent-a, absent-b") as caught:
        artifacts.restore_up_deadline(model, ["present", "absent-b", "absent-a"])
    assert caught.value.services == ("absent-a", "absent-b")
    assert artifacts.restore_up_deadline({"services": {}}, []) == 300


def test_restore_without_profiles_in_the_config_call_fails_instead_of_counting_zero(stack_case):
    _, docker, _, _, _, _, _ = stack_case
    docker.mutate_to_candidate()
    original = docker.call

    def old_shape(*args, **kwargs):
        if args[0] == "compose" and "config" in args:
            args = tuple(a for a in args if a not in ("--profile", "*"))
        return original(*args, **kwargs)
    docker.call = old_shape
    with pytest.raises(artifacts.StackError, match="omits services to start"):
        restore_stack(stack_case)
