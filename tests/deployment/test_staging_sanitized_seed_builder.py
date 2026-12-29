"""Isolated fixtures only. Never invoke gcloud or read workstation databases."""
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
from subprocess import run
import sys
import tempfile
import time

import pytest

from scripts.deploy import staging_build_sanitized_seed as builder

_REAL_NOW = builder.now

CREATED = datetime(2026, 11, 9, tzinfo=timezone.utc)
NAME = "pantheon-stg-sanitized-seed-20261109-v6"
DRY = ["--dry-run", "--snapshot-name", NAME, "--output", "fixture"]
STAGING_IMAGE = "postgres:16@sha256:cf78e76683b9ca8c5733cbbdce6c9262b45b6767934dd0a95e671f9a0fc20685"
FIXTURE_SSH_USER = "op_fixture"
FIXTURE_PUBKEY_TYPE = "ssh-ed25519"
FIXTURE_PUBKEY_BLOB = base64.b64encode(
    b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"\x11" * 32
).decode("ascii")
FIXTURE_PUBKEY = (FIXTURE_PUBKEY_TYPE, FIXTURE_PUBKEY_BLOB)
FIXTURE_PUBKEY_LINE = f"{FIXTURE_PUBKEY_TYPE} {FIXTURE_PUBKEY_BLOB}"
ALT_PUBKEY_BLOB = base64.b64encode(
    b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"\x22" * 32
).decode("ascii")
ALT_PUBKEY = (FIXTURE_PUBKEY_TYPE, ALT_PUBKEY_BLOB)
ALT_PUBKEY_LINE = f"{FIXTURE_PUBKEY_TYPE} {ALT_PUBKEY_BLOB}"
FIXTURE_PRIVATE_KEY_TEXT = "fixture-private-key-placeholder\n"
ALT_PRIVATE_KEY_TEXT = "alt-private-key-placeholder\n"
FIXTURE_HOSTKEY_BLOB = base64.b64encode(
    b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"\x33" * 32
).decode("ascii")
FIXTURE_KNOWN_HOSTS = f"{builder.DEV_SSH_HOST} ssh-ed25519 {FIXTURE_HOSTKEY_BLOB}"
ALT_HOSTKEY_BLOB = base64.b64encode(
    b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"\x44" * 32
).decode("ascii")
ALT_KNOWN_HOSTS = f"{builder.DEV_SSH_HOST} ssh-ed25519 {ALT_HOSTKEY_BLOB}"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected subprocess")

    monkeypatch.setattr(builder.subprocess, "run", unexpected)
    monkeypatch.setattr(builder, "now", lambda: CREATED)
    monkeypatch.delenv("STAGING_POSTGRES_IMAGE", raising=False)
    for var in (
        "DEV_DEPLOY_SSH_USER",
        "DEV_DEPLOY_SSH_KEY_FILE",
        "DEV_DEPLOY_SSH_KNOWN_HOSTS",
        "DEV_DEPLOY_SSH_KNOWN_HOSTS_FILE",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.parametrize("flag,value", [
    ("--source-project", "pantheon-prod-20260902"), ("--source-project", "dev"),
    ("--source-project", builder.STAGING), ("--source-host", "production"),
    ("--source-host", "pantheon-dev-deploy.example.org"), ("--source-host", "localhost"),
    ("--source-environment", "staging_synthetic"), ("--source-environment", "prod_snapshot"),
    ("--project", builder.DEV), ("--project", "pantheon-prod"), ("--zone", "asia-east1-a"),
    ("--retention-days", "0"), ("--retention-days", "8"), ("--retention-days", "True"),
])
def test_rejects_unverified_routes_and_ttl(flag, value):
    with pytest.raises(SystemExit):
        builder.arguments([*DRY, flag, value])


def test_offline(tmp_path):
    path = tmp_path / "seed"
    meta = builder.offline(NAME, 7, CREATED, path)
    assert meta == json.loads((path / builder.METADATA).read_bytes())
    assert meta["pii_masked"] is meta["secrets_excluded"] is meta["dry_run"] is True
    row = json.loads((path / "dataset.json").read_bytes())["tables"][builder.EVENTS][0]
    assert row["lease_token"] == row["payload"]["phone"] == "[REDACTED]"
    assert row["payload"]["email"].endswith("@pantheon.internal")
    assert "api_key" not in row["payload"]
    with pytest.raises(FileExistsError):
        builder.offline(NAME, 7, CREATED, path)


@pytest.fixture
def seed(tmp_path):
    path = tmp_path / "seed"
    builder.offline(NAME, 7, CREATED, path)
    return json.loads((path / "dataset.json").read_bytes()), (path / "schema.sql").read_bytes()


@pytest.mark.parametrize("days", [1, 7])
def test_expiry(seed, days):
    dataset, schema = seed
    dataset["metadata"]["retention_days"] = days
    expires = CREATED + timedelta(days=days)
    builder.verify(dataset, NAME, schema, expires - timedelta(microseconds=1))
    for at in (CREATED - timedelta(seconds=1), expires, datetime(2026, 12, 26, tzinfo=timezone.utc)):
        with pytest.raises(builder.Error, match="future or expired"):
            builder.verify(dataset, NAME, schema, at)


@pytest.mark.parametrize("field", ["dataset_sha256", "schema_migration_sha256", "created_at",
                                   "snapshot_name", "pii_masked", "secrets_excluded"])
def test_missing_metadata(seed, field):
    dataset, schema = seed
    del dataset["metadata"][field]
    with pytest.raises(ValueError):
        builder.verify(dataset, NAME, schema, CREATED)


def test_tampering(seed):
    dataset, schema = seed
    with pytest.raises(builder.Error):
        builder.verify(dataset, NAME, schema + b" ", CREATED)
    with pytest.raises(builder.Error):
        builder.verify(dataset, NAME + "1", schema, CREATED)
    dataset["tables"][builder.EVENTS][0]["event_id"] = "different"
    with pytest.raises(builder.Error, match="dataset mismatch"):
        builder.verify(dataset, NAME, schema, CREATED)


@pytest.mark.parametrize("name", [NAME.replace("09-v", "08-v"), NAME + "-prod", NAME[:-1] + "0", "other"])
def test_name_bound_to_creation_day(name):
    with pytest.raises(builder.Error):
        builder.check_name(name, CREATED)


SCHEMA = b"CREATE TABLE public.telemetry_events (event_id text);"
LIVE = ["--live", "--snapshot-name", NAME, "--schema-sha256", builder.digest(SCHEMA),
        "--password-secret", "pantheon-stg-postgres-password"]


class Cloud:
    """Record actual gcloud/ssh arguments. Simulate inserts that fail after creation."""

    def __init__(self, key_file=None):
        self.key_file = key_file
        self.vm = {
            "id": builder.VM_ID, "status": "RUNNING", "name": builder.VM,
            "selfLink": builder.resource_link(builder.DEV, "instances", builder.VM),
            "metadata": {"fingerprint": "dev-vm-fp"},
        }
        self.dev_project_metadata = {
            "name": builder.DEV,
            "commonInstanceMetadata": {
                "fingerprint": "dev-proj-fp",
                "kind": "compute#metadata",
                "items": [{"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE}"}],
            },
        }
        self.dev_oslogin_profile = {
            "posixAccounts": [{
                "primary": True,
                "username": FIXTURE_SSH_USER,
                "operatingSystemType": "LINUX",
            }],
            "sshPublicKeys": {
                "fp1": {"key": FIXTURE_PUBKEY_LINE},
            },
        }
        self.project_metadata = {
            "name": builder.STAGING,
            "commonInstanceMetadata": {"fingerprint": "fp-initial", "kind": "compute#metadata"},
        }
        self.inventory = {"snapshots": {}, "disks": {}, "instances": {}}
        self.catalog = {builder.EVENTS: {"event_id": "text"}, "other.empty": {"id": "text"}}
        self.rows = [{"event_id": "seed-17"}]
        self.steps = []
        self.calls = []
        self.dev_ssh_calls = []
        self.dev_ssh_hook = None
        self.deleted = []
        self.fail = None

    def step(self, action):
        self.steps.append(action)
        if action == self.fail:
            raise RuntimeError("simulated failure")

    def _assert_no_metadata_mutation(self, args):
        forbidden = {"add-metadata", "remove-metadata", "set-metadata"}
        assert not any(arg in forbidden for arg in args), f"metadata mutation forbidden: {args}"

    def _assert_staging_ssh_args(self, host, instance_id, args):
        assert "--tunnel-through-iap" in args
        assert "--ssh-key-expire-after=30m" in args
        assert args[1:3] == ("ssh", host)
        command = args[-1]
        assert "project/project-id" in command and builder.STAGING in command
        assert "instance/name" in command and host in command
        assert "instance/id" in command and str(instance_id) in command

    def run_dev_ssh(self, user, key_file, pinned_known_hosts, remote_script, data=b"", timeout=600):
        key_path = Path(key_file)
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
        if self.key_file is not None:
            assert key_path != self.key_file
        assert key_path.read_text(encoding="utf-8") == FIXTURE_PRIVATE_KEY_TEXT
        assert pinned_known_hosts == [FIXTURE_KNOWN_HOSTS]
        assert "project/project-id" in remote_script and builder.DEV in remote_script
        assert "instance/name" in remote_script and builder.VM in remote_script
        assert "instance/id" in remote_script and builder.VM_ID in remote_script
        assert builder.DEV_EXEC in remote_script
        call = (user, key_path, list(pinned_known_hosts), remote_script, data)
        self.dev_ssh_calls.append(call)
        self.calls.append((builder.DEV, ("dev-ssh", user, remote_script)))
        if self.dev_ssh_hook is not None:
            result = self.dev_ssh_hook(call)
            if result is not None:
                return result
        if "pg_dump" in remote_script:
            return SCHEMA
        assert b"READ ONLY" in data and b"LIMIT 20" in data
        return builder.canonical(self.catalog) + b"\n" + builder.canonical(self.rows)

    def __call__(self, project, *args, data=b"", **kwargs):
        assert "fixture-password" not in str(args)
        self._assert_no_metadata_mutation(args)
        self.calls.append((project, args))
        if project == builder.DEV:
            assert args[:2] != ("compute", "ssh"), f"gcloud compute ssh forbidden on Dev: {args}"
            assert not any("ssh-key-expire-after" in str(a) for a in args)
            if args == ("compute", "project-info", "describe", "--format=json"):
                return builder.canonical(self.dev_project_metadata)
            if args == ("compute", "instances", "describe", builder.VM, f"--zone={builder.ZONE}", "--format=json"):
                return builder.canonical(self.vm)
            if args == ("compute", "os-login", "describe-profile", "--format=json"):
                return builder.canonical(self.dev_oslogin_profile)
            raise AssertionError(f"unexpected Dev gcloud call: {args}")

        assert project == builder.STAGING
        if args[0] == "secrets":
            self.step("secret")
            return b"fixture-password"
        assert args[0] == "compute"
        if args[1:3] == ("project-info", "describe"):
            assert args == ("compute", "project-info", "describe", "--format=json")
            self.steps.append("project-meta")
            return builder.canonical(self.project_metadata)
        if args[1] == "ssh":
            host = args[2]
            assert host in self.inventory["instances"]
            self._assert_staging_ssh_args(host, self.inventory["instances"][host]["id"], args)
            return self.remote(args[-1], data)
        kind, verb = args[1:3]
        group = self.inventory[kind]
        if verb == "list":
            return builder.canonical(list(group.values()))
        name = args[3]
        if verb == "delete":
            self.deleted.append(name)
            del group[name]
            return b""
        assert verb == "create" and name not in group
        labels = next(a.split("=", 1)[1] for a in args if a.startswith("--labels="))
        row = group[name] = {"id": str(len(self.steps) + 1), "name": name,
                             "selfLink": builder.resource_link(project, kind, name),
                             "labels": dict(pair.split("=") for pair in labels.split(","))}
        if kind == "disks":
            self.step("boot" if name.endswith("-boot") else "data")
        elif kind == "instances":
            assert "--no-service-account" in args
            assert "--no-scopes" in args
            assert "--metadata=enable-oslogin=TRUE,block-project-ssh-keys=TRUE" in args
            meta_raw = next(a.split("=", 1)[1] for a in args if a.startswith("--metadata="))
            row["metadata"] = {
                "fingerprint": "vm-fp-1",
                "items": [{"key": k, "value": v} for pair in meta_raw.split(",")
                          for k, v in [pair.split("=", 1)]],
            }
            self.disk = self.inventory["disks"][name + "-data"]
            row["disks"] = [{"deviceName": "boot", "boot": True},
                            {"deviceName": "staging-data", "source": self.disk["selfLink"], "boot": False}]
            self.step("vm")
        else:
            assert "--source-disk=" + self.disk["name"] in args and self.steps[-1] == "unmount"
            row.update(status="READY", sourceDiskId=self.disk["id"], sourceDisk=self.disk["selfLink"])
            self.step("snapshot")
        return b""

    def remote(self, cmd, data):
        if "mkfs.ext4" in cmd:
            assert "/dev/disk/by-id/google-staging-data" in cmd
            assert f"docker pull {STAGING_IMAGE}\n" in cmd
            self.step("format")
        elif "docker run" in cmd:
            assert data == b"fixture-password" and "/seed/postgres:/var/lib/postgresql/data" in cmd
            assert f"POSTGRES_PASSWORD_FILE=/run/password {STAGING_IMAGE}\n" in cmd
            self.step("initdb")
        elif "sha256sum" in cmd:
            assert data == SCHEMA
            self.step("schema")
        elif b"INSERT INTO" in data:
            assert builder.canonical(self.rows).hex().encode() in data
            self.step("load")
        elif b"information_schema" in data:
            self.step("catalog")
            return builder.canonical(self.catalog)
        elif b"row_to_json" in data:
            self.step("readback")
            assert b'"other"."empty"' in data
            return builder.canonical({builder.EVENTS: self.rows, "other.empty": []})
        elif builder.METADATA in cmd:
            self.step("metadata")
            return data
        elif "umount" in cmd:
            assert "docker stop" in cmd
            self.step("unmount")
        else:
            assert "true" in cmd
            self.step("ssh")
        return b""


def _write_fixture_key(tmp_path, name="dev_fixture_key", mode=0o600, content=FIXTURE_PRIVATE_KEY_TEXT):
    key_file = tmp_path / name
    key_file.write_text(content, encoding="utf-8")
    key_file.chmod(mode)
    return key_file


@pytest.fixture
def fake(monkeypatch, tmp_path):
    key_file = _write_fixture_key(tmp_path)
    monkeypatch.setenv("DEV_DEPLOY_SSH_USER", FIXTURE_SSH_USER)
    monkeypatch.setenv("DEV_DEPLOY_SSH_KEY_FILE", str(key_file))
    monkeypatch.setenv("DEV_DEPLOY_SSH_KNOWN_HOSTS", FIXTURE_KNOWN_HOSTS)

    def fake_read_public_key(path):
        key_path = Path(path)
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
        text = key_path.read_text(encoding="utf-8")
        if text == FIXTURE_PRIVATE_KEY_TEXT:
            return FIXTURE_PUBKEY
        if text == ALT_PRIVATE_KEY_TEXT:
            return ALT_PUBKEY
        pytest.fail(f"unexpected key content at {path}")

    monkeypatch.setattr(builder, "read_public_key", fake_read_public_key)
    mock = Cloud(key_file=key_file)
    monkeypatch.setattr(builder, "cloud", mock)
    monkeypatch.setattr(builder, "run_dev_ssh", mock.run_dev_ssh)
    return mock


@pytest.mark.parametrize("env,cli", [(False, False), (True, False), (False, True), (True, True)])
def test_build_and_cleanup(fake, capsys, monkeypatch, env, cli):
    if env:
        monkeypatch.setenv("STAGING_POSTGRES_IMAGE", STAGING_IMAGE)
    extra = ["--postgres-image", STAGING_IMAGE] if cli else []
    assert builder.main([*LIVE, *extra]) == 0
    out = capsys.readouterr()
    meta = json.loads(out.out)
    assert not meta["dry_run"] and "fixture-password" not in str(out)
    assert fake.steps[-2:] == ["snapshot", "project-meta"]
    assert not fake.inventory["disks"] and not fake.inventory["instances"]
    snapshot = fake.inventory["snapshots"][NAME]
    assert int(snapshot["labels"]["expires_at_epoch"]) == int(CREATED.timestamp()) + 7 * 86400
    assert len(fake.deleted) == 3 and fake.deleted[1:] == [fake.deleted[0] + "-data", "stg-seed-builder-boot"]


@pytest.mark.parametrize("image", [
    "", "postgres:16", "postgres:16@sha256:" + "0" * 64,
    STAGING_IMAGE.replace(":16@", ":17@"), STAGING_IMAGE.replace("postgres", "other"),
    "postgres:16-alpine@sha256:6b202572e5a92a4938fa080be515ad270515fc2d4a5850fa4ca10b0bd3efad89",
])
def test_image_drift_rejected_before_cloud(monkeypatch, image):
    monkeypatch.setenv("STAGING_POSTGRES_IMAGE", STAGING_IMAGE)
    with pytest.raises(SystemExit) as error:
        builder.arguments([*LIVE, "--postgres-image", image])
    assert error.value.code == 2

    monkeypatch.setenv("STAGING_POSTGRES_IMAGE", image)
    with pytest.raises(builder.Error, match="conflicting deployment identity"):
        builder.dev_schema()
    assert builder.main(LIVE) == 1
    assert builder.main([*LIVE, "--postgres-image", STAGING_IMAGE]) == 1


@pytest.mark.parametrize("step", ["boot", "data", "vm", "ssh", "format", "secret", "initdb", "schema",
                                  "load", "catalog", "readback", "metadata", "unmount", "snapshot"])
def test_compensates_partial_creation(fake, step):
    fake.fail = step
    with pytest.raises(RuntimeError, match="simulated"):
        builder.live(builder.arguments(LIVE), CREATED)
    assert not any(fake.inventory.values())
    project_meta_calls = [
        c for c in fake.calls
        if c == (builder.STAGING, ("compute", "project-info", "describe", "--format=json"))
    ]
    assert len(project_meta_calls) >= 2


@pytest.mark.parametrize("kind,suffix", [("disks", "-data"), ("instances", ""), ("snapshots", "")])
def test_collision_is_untouched(fake, monkeypatch, kind, suffix):
    monkeypatch.setattr(builder.secrets, "token_hex", lambda _: "abc")
    name = NAME if kind == "snapshots" else "stg-seed-abc" + suffix
    existing = {"name": name, "id": "88"}
    fake.inventory[kind][name] = existing
    assert builder.main(LIVE) == 1
    assert name not in fake.deleted and fake.inventory[kind][name] is existing


def test_refuses_unpinned_schema_or_host_before_staging_writes(fake, monkeypatch):
    assert builder.main([*LIVE, "--schema-sha256", "sha256:" + "0" * 64]) == 1
    fake.vm["id"] = "99"
    assert builder.main(LIVE) == 1
    fake.vm["id"] = builder.VM_ID
    monkeypatch.setenv("STAGING_GCP_PROJECT_ID", "prod")
    assert builder.main(LIVE) == 1
    assert set(fake.steps) == {"project-meta"}
    assert len(fake.steps) == 4
    assert not any(fake.inventory.values())
    assert not _staging_ssh_calls(fake)


def test_cannot_publish_fixture_or_external_secret(fake):
    for extra in (["--output", "fixture"], ["--password-secret", "prod-password"]):
        assert builder.main([*LIVE, *extra]) == 1
    assert not fake.steps


@pytest.fixture
def postgres(tmp_path):
    """Exercise the real SQL against two disposable DBs, on a private socket only."""
    if os.geteuid() == 0 or not all(shutil.which(tool) for tool in ("initdb", "postgres", "psql", "pg_dump")):
        pytest.skip("requires unprivileged local PostgreSQL 16 binaries")
    if " 16." not in run(["postgres", "--version"], check=True, capture_output=True, text=True).stdout:
        pytest.skip("requires PostgreSQL 16")
    with tempfile.TemporaryDirectory() as socket:
        data = tmp_path / "db"
        env = {"PATH": os.environ["PATH"], "LD_LIBRARY_PATH": os.getenv("LD_LIBRARY_PATH", ""),
               "PGHOST": socket, "PGUSER": "postgres", "PGDATABASE": "postgres", "LC_ALL": "C"}

        def client(command, sql=b"", db="postgres"):
            return run(shlex.split(command), env={**env, "PGDATABASE": db}, check=True,
                       input=sql, stdout=subprocess.PIPE, timeout=20).stdout

        run(["initdb", "-D", data, "-U", "postgres", "--no-sync", "--locale=C", "-E", "UTF8"],
            env=env, check=True, timeout=20)
        process = subprocess.Popen(["postgres", "-D", data, "-k", socket, "-h", ""], env=env)
        try:
            for _ in range(100):
                if list(Path(socket).glob(".s.PGSQL.5432")):
                    try:
                        client(builder.PSQL, b"SELECT 1;")
                        break
                    except subprocess.CalledProcessError:
                        pass
                time.sleep(0.05)
            client(builder.PSQL, b"""
                CREATE DATABASE pantheon;
                CREATE DATABASE pantheon_staging;
            """)
            client(builder.PSQL, b"""
                CREATE TABLE public.telemetry_events (
                  event_id text PRIMARY KEY, event_type text, created_at timestamptz,
                  payload jsonb, ingested_seq bigserial, ingested_at timestamptz);
                CREATE SCHEMA other;
                CREATE TABLE other.empty (id text);
                INSERT INTO public.telemetry_events
                  SELECT n::text, 'test', now(), '{"token":"fixture-secret"}', n, now()
                  FROM generate_series(1, 25) n;
            """, "pantheon")
            yield client, env
        finally:
            process.terminate()
            try:
                assert process.wait(timeout=10) == 0
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                raise


def test_postgres_round_trip(fake, postgres, monkeypatch, tmp_path):
    client, env = postgres
    schema = builder.normalized_schema(client(builder.DUMP, db="pantheon"))

    def dev_transport(user, key_file, pinned_known_hosts, remote_script, data=b"", timeout=600):
        assert pinned_known_hosts == [FIXTURE_KNOWN_HOSTS]
        return client(remote_script.split(builder.DEV_EXEC)[1], data, "pantheon")

    def transport(project, *args, data=b"", **kwargs):
        if args[:2] == ("compute", "ssh"):
            assert project == builder.STAGING
            command = args[-1]
            if "sha256sum" in command:
                assert data == schema
                return client(builder.PSQL, data, "pantheon_staging")
            if builder.STG_EXEC + builder.PSQL in command:
                assert b"fixture-secret" not in data
                return client(builder.PSQL, data, "pantheon_staging")
            if builder.METADATA in command:
                (tmp_path / "sanitized").mkdir()
                (tmp_path / builder.METADATA).write_bytes(data)
        return fake(project, *args, data=data, **kwargs)

    monkeypatch.setattr(builder, "run_dev_ssh", dev_transport)
    monkeypatch.setattr(builder, "cloud", transport)
    meta = builder.live(builder.arguments([*LIVE, "--schema-sha256", builder.digest(schema)]), CREATED)
    assert meta["schema_migration_sha256"] == builder.digest(schema)
    # Run the repository's pre-start collector itself. Substitute just the
    # Docker/mount interface, routing its queries to the private test socket.
    (tmp_path / "state").mkdir()
    (tmp_path / "state/manifest.json").write_text("{}")
    (tmp_path / "state/compose.env").touch()
    (tmp_path / "docker-compose.staging.yml").touch()
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets/staging.secrets.env").touch()
    (tmp_path / "secrets/postgres_password").write_text("fixture-only")
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/bash
set -eu
if [[ $1 == compose ]]; then
    if [[ ${!#} == postgres ]]; then echo seed-db; fi
    exit 0
fi
[[ $1 == exec && $5 == psql ]]
exec psql -X -qAt -v ON_ERROR_STOP=1 -d pantheon_staging -c "${!#}"
""")
    docker.chmod(0o700)
    collector = Path(__file__).resolve().parents[2] / "deploy/staging/pantheon-staging-collect-gates"
    result = run([sys.executable, collector, "verify-pre-start", "--release-id", "fixture"],
                 env={**env, "STAGING_ROOT": str(tmp_path), "STAGING_DATA_MOUNT": str(tmp_path),
                      "DOCKER_BIN": str(docker), "SUDO_BIN": "", "MOUNTPOINT_BIN": "true"},
                 check=True, stdout=subprocess.PIPE, timeout=30)
    record = json.loads(result.stdout)
    assert record["verified"] and record["snapshot_name"] == NAME
    assert record["row_counts"] == {builder.EVENTS: 20, "other.empty": 0}
    assert record["live_dataset_sha256"] == record["metadata_dataset_sha256"] == meta["dataset_sha256"]


def test_snapshot_inventory_cap(fake):
    fake.inventory["snapshots"] = {name: {"name": name} for name in (NAME + "1", NAME + "2")}
    assert builder.main(LIVE) == 1
    assert not fake.steps and not fake.deleted


def test_replacement_is_not_deleted(fake):
    build = builder.Build(CREATED)
    name = build.host
    row = {"name": name, "id": "9", "labels": {"seed_build": build.token},
           "selfLink": builder.resource_link(builder.STAGING, "instances", name)}
    fake.inventory["instances"][name] = row
    build.cleanup("instances", name, {"id": "8"})
    row["labels"].clear()
    build.cleanup("instances", name, {})
    assert not fake.deleted


@pytest.mark.parametrize("bad", [b"\\! whoami", b"CREATE FOREIGN TABLE foo", b"person@example.org"])
def test_unsafe_schema_refused_before_upload(bad):
    with pytest.raises(builder.Error):
        builder.normalized_schema(SCHEMA + b"\n" + bad)


@pytest.mark.parametrize("corrupt", ["row", "catalog", "metadata", "snapshot"])
def test_rejects_remote_tamper_and_compensates(fake, monkeypatch, corrupt):
    def transport(project, *args, data=b"", **kwargs):
        out = fake(project, *args, data=data, **kwargs)
        if project == builder.STAGING:
            if corrupt == "row" and b"row_to_json" in data:
                return out.replace(b"seed-17", b"seed-18")
            if corrupt == "catalog" and b"information_schema" in data:
                return out.replace(b"text", b"bytea")
            if corrupt == "metadata" and builder.METADATA in args[-1]:
                return out.replace(b"2026-11-09", b"2026-11-08")
            if corrupt == "snapshot" and args[1:3] == ("snapshots", "create"):
                fake.inventory["snapshots"][NAME]["sourceDiskId"] = "999"
        return out

    monkeypatch.setattr(builder, "cloud", transport)
    assert builder.main(LIVE) == 1
    assert not any(fake.inventory.values())


def test_failed_cleanup_revokes_snapshot_and_continues_other_deletes(fake, monkeypatch):
    def fail_delete(project, *args, **kwargs):
        if args[1:3] == ("disks", "delete") and args[3].endswith("-data"):
            raise OSError("cannot delete")
        return fake(project, *args, **kwargs)

    monkeypatch.setattr(builder, "cloud", fail_delete)
    monkeypatch.setattr(builder.time, "sleep", lambda seconds: None)
    assert builder.main(LIVE) == 1
    assert not fake.inventory["snapshots"] and not fake.inventory["instances"]
    assert list(fake.inventory["disks"]) == [fake.disk["name"]]


def test_identity_guard_rejects_staging_misconfiguration_before_cloud(monkeypatch):
    monkeypatch.setenv("DEV_DEPLOY_SSH_HOST", "prod.example.org")
    assert builder.main(LIVE) == 1


def test_rejects_non_seed_source_and_bool_retention(seed):
    dataset, schema = seed
    dataset["metadata"]["source_environment"] = "nonprod_seed"
    with pytest.raises(builder.Error):
        builder.verify(dataset, NAME, schema, CREATED)
    dataset["metadata"].update(source_environment=builder.SOURCE, retention_days=True)
    with pytest.raises(builder.Error):
        builder.verify(dataset, NAME, schema, CREATED)


def _dev_vm_describe_indices(fake):
    return [
        i for i, (project, args) in enumerate(fake.calls)
        if project == builder.DEV and args == (
            "compute", "instances", "describe", builder.VM, f"--zone={builder.ZONE}", "--format=json"
        )
    ]


def _dev_project_meta_calls(fake):
    return [
        i for i, (project, args) in enumerate(fake.calls)
        if project == builder.DEV and args == ("compute", "project-info", "describe", "--format=json")
    ]


def _dev_ssh_event_indices(fake):
    return [
        i for i, (project, args) in enumerate(fake.calls)
        if project == builder.DEV and args and args[0] == "dev-ssh"
    ]


def _dev_oslogin_profile_calls(fake):
    return [
        i for i, (project, args) in enumerate(fake.calls)
        if project == builder.DEV and args == ("compute", "os-login", "describe-profile", "--format=json")
    ]


def _staging_meta_calls(fake):
    return [
        i for i, (project, args) in enumerate(fake.calls)
        if project == builder.STAGING and args == ("compute", "project-info", "describe", "--format=json")
    ]


def _staging_ssh_calls(fake):
    return [
        i for i, (project, args) in enumerate(fake.calls)
        if project == builder.STAGING and args[:2] == ("compute", "ssh")
    ]


def _vm_create_calls(fake):
    return [
        (i, args) for i, (project, args) in enumerate(fake.calls)
        if project == builder.STAGING and args[:3] == ("compute", "instances", "create")
    ]


def _vm_list_calls(fake):
    return [
        i for i, (project, args) in enumerate(fake.calls)
        if project == builder.STAGING and args[:3] == ("compute", "instances", "list")
    ]


@pytest.mark.parametrize("preexisting_items", [
    None,
    [{"key": "serial-port-enable", "value": "FALSE"}],
])
def test_os_login_flags_readback_order_and_expiring_ssh_keys(fake, preexisting_items):
    if preexisting_items is not None:
        fake.project_metadata["commonInstanceMetadata"]["items"] = list(preexisting_items)
    assert builder.main(LIVE) == 0

    meta_idx = _staging_meta_calls(fake)
    assert len(meta_idx) == 2
    first_write = min(
        i for i, (project, args) in enumerate(fake.calls)
        if project == builder.STAGING and args[:3] in (
            ("compute", "disks", "create"),
            ("compute", "instances", "create"),
            ("compute", "snapshots", "create"),
        )
    )
    vm_create_idx, vm_create_args = _vm_create_calls(fake)[0]
    assert "--metadata=enable-oslogin=TRUE,block-project-ssh-keys=TRUE" in vm_create_args
    assert "--no-service-account" in vm_create_args
    assert "--no-scopes" in vm_create_args
    assert "--tags=pantheon-iap" in vm_create_args

    vm_readback_after_create = [i for i in _vm_list_calls(fake) if i > vm_create_idx]
    assert vm_readback_after_create
    ssh_idx = _staging_ssh_calls(fake)
    assert ssh_idx
    assert meta_idx[0] < first_write < vm_create_idx < vm_readback_after_create[0] < ssh_idx[0]

    last_delete = max(
        i for i, (project, args) in enumerate(fake.calls)
        if project == builder.STAGING and len(args) >= 3 and args[2] == "delete"
    )
    assert meta_idx[-1] > last_delete

    all_ssh = [args for _, args in fake.calls if args[:2] == ("compute", "ssh")]
    assert len(all_ssh) >= 3
    for args in all_ssh:
        assert "--tunnel-through-iap" in args
        assert "--ssh-key-expire-after=30m" in args


@pytest.mark.parametrize("case", [
    "absent",
    "empty_dict",
    "empty_items",
    "missing_oslogin",
    "missing_block",
    "item_missing_key",
    "item_missing_value",
])
def test_rejects_missing_builder_vm_metadata_before_first_ssh(fake, monkeypatch, case):
    def transport(project, *args, data=b"", **kwargs):
        out = fake(project, *args, data=data, **kwargs)
        if project == builder.STAGING and args[:3] == ("compute", "instances", "create"):
            row = next(iter(fake.inventory["instances"].values()))
            if case == "absent":
                row.pop("metadata", None)
            elif case == "empty_dict":
                row["metadata"] = {}
            elif case == "empty_items":
                row["metadata"] = {"fingerprint": "vm-fp-1", "items": []}
            elif case == "missing_oslogin":
                row["metadata"]["items"] = [{"key": "block-project-ssh-keys", "value": "TRUE"}]
            elif case == "missing_block":
                row["metadata"]["items"] = [{"key": "enable-oslogin", "value": "TRUE"}]
            elif case == "item_missing_key":
                row["metadata"]["items"] = [
                    {"value": "TRUE"},
                    {"key": "block-project-ssh-keys", "value": "TRUE"},
                ]
            elif case == "item_missing_value":
                row["metadata"]["items"] = [
                    {"key": "enable-oslogin"},
                    {"key": "block-project-ssh-keys", "value": "TRUE"},
                ]
        return out

    monkeypatch.setattr(builder, "cloud", transport)
    assert builder.main(LIVE) == 1
    assert not _staging_ssh_calls(fake)
    assert not any(fake.inventory.values())
    assert len(_staging_meta_calls(fake)) >= 2


@pytest.mark.parametrize("case", [
    "oslogin_false",
    "oslogin_lowercase",
    "block_false",
    "block_empty",
    "duplicate_oslogin",
    "ssh_keys_present",
    "sshKeys_present",
    "ssh_keys_uppercase",
    "service_account_attached",
    "wrong_name",
    "wrong_self_link",
])
def test_rejects_wrong_builder_vm_metadata_and_identity_before_first_ssh(fake, monkeypatch, case):
    def transport(project, *args, data=b"", **kwargs):
        out = fake(project, *args, data=data, **kwargs)
        if project == builder.STAGING and args[:3] == ("compute", "instances", "create"):
            row = next(iter(fake.inventory["instances"].values()))
            if case == "oslogin_false":
                row["metadata"]["items"] = [
                    {"key": "enable-oslogin", "value": "FALSE"},
                    {"key": "block-project-ssh-keys", "value": "TRUE"},
                ]
            elif case == "oslogin_lowercase":
                row["metadata"]["items"] = [
                    {"key": "enable-oslogin", "value": "true"},
                    {"key": "block-project-ssh-keys", "value": "TRUE"},
                ]
            elif case == "block_false":
                row["metadata"]["items"] = [
                    {"key": "enable-oslogin", "value": "TRUE"},
                    {"key": "block-project-ssh-keys", "value": "FALSE"},
                ]
            elif case == "block_empty":
                row["metadata"]["items"] = [
                    {"key": "enable-oslogin", "value": "TRUE"},
                    {"key": "block-project-ssh-keys", "value": ""},
                ]
            elif case == "duplicate_oslogin":
                row["metadata"]["items"] = [
                    {"key": "enable-oslogin", "value": "FALSE"},
                    {"key": "enable-oslogin", "value": "TRUE"},
                    {"key": "block-project-ssh-keys", "value": "TRUE"},
                ]
            elif case == "ssh_keys_present":
                row["metadata"]["items"].append({"key": "ssh-keys", "value": "user:ssh-ed25519 AAAA"})
            elif case == "sshKeys_present":
                row["metadata"]["items"].append({"key": "sshKeys", "value": "user:ssh-ed25519 AAAA"})
            elif case == "ssh_keys_uppercase":
                row["metadata"]["items"].append({"key": "SSH-KEYS", "value": "user:ssh-ed25519 AAAA"})
            elif case == "service_account_attached":
                row["serviceAccounts"] = [{"email": "unexpected@example.iam.gserviceaccount.com"}]
            elif case == "wrong_name":
                row["name"] = "stg-seed-other"
            elif case == "wrong_self_link":
                row["selfLink"] = builder.resource_link(builder.DEV, "instances", row["name"])
        return out

    monkeypatch.setattr(builder, "cloud", transport)
    assert builder.main(LIVE) == 1
    assert not _staging_ssh_calls(fake)
    assert not fake.inventory["disks"] and not fake.inventory["snapshots"]
    if case in ("wrong_name", "wrong_self_link"):
        assert len(fake.inventory["instances"]) == 1
    else:
        assert not fake.inventory["instances"]
    assert len(_staging_meta_calls(fake)) >= 2


@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize("case", [
    "missing_common",
    "missing_fingerprint",
    "wrong_project",
    "items_not_list",
    "duplicate_key",
])
def test_rejects_malformed_staging_project_metadata(fake, monkeypatch, phase, case):
    meta_seen = 0

    def corrupt(doc):
        if case == "missing_common":
            doc.pop("commonInstanceMetadata", None)
        elif case == "missing_fingerprint":
            doc["commonInstanceMetadata"].pop("fingerprint", None)
        elif case == "wrong_project":
            doc["name"] = builder.DEV
        elif case == "items_not_list":
            doc["commonInstanceMetadata"]["items"] = {"enable-oslogin": "TRUE"}
        elif case == "duplicate_key":
            doc["commonInstanceMetadata"]["items"] = [
                {"key": "ssh-keys", "value": "a"},
                {"key": "ssh-keys", "value": "b"},
            ]

    def transport(project, *args, data=b"", **kwargs):
        nonlocal meta_seen
        out = fake(project, *args, data=data, **kwargs)
        if project == builder.STAGING and args == ("compute", "project-info", "describe", "--format=json"):
            meta_seen += 1
            if (phase == "before" and meta_seen == 1) or (phase == "after" and meta_seen >= 2):
                doc = json.loads(out)
                corrupt(doc)
                return builder.canonical(doc)
        return out

    monkeypatch.setattr(builder, "cloud", transport)
    assert builder.main(LIVE) == 1
    assert not any(fake.inventory.values())
    if phase == "before":
        assert not _staging_ssh_calls(fake)
        assert not _vm_create_calls(fake)


@pytest.mark.parametrize("drift", ["add_ssh_key", "fingerprint_only"])
def test_detects_staging_project_metadata_drift_on_success_path(fake, monkeypatch, drift):
    def transport(project, *args, data=b"", **kwargs):
        out = fake(project, *args, data=data, **kwargs)
        if project == builder.STAGING and args[:3] == ("compute", "snapshots", "create"):
            if drift == "add_ssh_key":
                fake.project_metadata["commonInstanceMetadata"]["items"] = [
                    {"key": "ssh-keys", "value": "op:ssh-ed25519 AAAA"}
                ]
            else:
                fake.project_metadata["commonInstanceMetadata"]["fingerprint"] = "fp-drifted"
        return out

    monkeypatch.setattr(builder, "cloud", transport)
    assert builder.main(LIVE) == 1
    assert not any(fake.inventory.values())
    assert len(_staging_meta_calls(fake)) >= 2


@pytest.mark.parametrize("failure_mode", ["format_failure", "vm_metadata_mismatch"])
def test_detects_staging_project_metadata_drift_on_failure_paths(fake, monkeypatch, failure_mode):
    if failure_mode == "format_failure":
        fake.fail = "format"

    def transport(project, *args, data=b"", **kwargs):
        out = fake(project, *args, data=data, **kwargs)
        if project == builder.STAGING and args[:3] == ("compute", "instances", "create"):
            if failure_mode == "vm_metadata_mismatch":
                row = next(iter(fake.inventory["instances"].values()))
                row["metadata"]["items"] = [
                    {"key": "enable-oslogin", "value": "FALSE"},
                    {"key": "block-project-ssh-keys", "value": "TRUE"},
                ]
            fake.project_metadata["commonInstanceMetadata"]["items"] = [
                {"key": "ssh-keys", "value": "op:ssh-ed25519 AAAA"}
            ]
        return out

    monkeypatch.setattr(builder, "cloud", transport)
    with pytest.raises(builder.Error, match="staging project metadata changed"):
        builder.live(builder.arguments(LIVE), CREATED)
    assert not any(fake.inventory.values())
    assert len(_staging_meta_calls(fake)) >= 2
    if failure_mode == "vm_metadata_mismatch":
        assert not _staging_ssh_calls(fake)


@pytest.mark.parametrize("drift", [False, True])
def test_cleanup_failure_still_checks_staging_project_metadata(fake, monkeypatch, drift):
    def fail_delete(project, *args, **kwargs):
        if args[1:3] == ("disks", "delete") and args[3].endswith("-data"):
            if drift:
                fake.project_metadata["commonInstanceMetadata"]["fingerprint"] = "fp-after-cleanup-fail"
            raise OSError("cannot delete")
        return fake(project, *args, **kwargs)

    monkeypatch.setattr(builder, "cloud", fail_delete)
    monkeypatch.setattr(builder.time, "sleep", lambda seconds: None)
    if drift:
        with pytest.raises(builder.Error, match="staging project metadata changed"):
            builder.live(builder.arguments(LIVE), CREATED)
    else:
        assert builder.main(LIVE) == 1
    assert not fake.inventory["snapshots"] and not fake.inventory["instances"]
    assert list(fake.inventory["disks"]) == [fake.disk["name"]]
    assert len(_staging_meta_calls(fake)) >= 2


@pytest.mark.parametrize("replacement", ["different_id", "missing_label"])
def test_metadata_mismatch_cleanup_protects_replaced_vm(fake, monkeypatch, replacement):
    replaced_name = None

    def transport(project, *args, data=b"", **kwargs):
        nonlocal replaced_name
        out = fake(project, *args, data=data, **kwargs)
        if project == builder.STAGING and args[:3] == ("compute", "instances", "create"):
            row = next(iter(fake.inventory["instances"].values()))
            replaced_name = row["name"]
            row["metadata"]["items"] = [
                {"key": "enable-oslogin", "value": "FALSE"},
                {"key": "block-project-ssh-keys", "value": "TRUE"},
            ]
        elif project == builder.STAGING and args[:3] == ("compute", "instances", "list") and replaced_name:
            row = fake.inventory["instances"].get(replaced_name)
            if row and any(a == "list" for a in args):
                # Mutate only on the cleanup readback (second list after create).
                if len([i for i in _vm_list_calls(fake) if i > _vm_create_calls(fake)[0][0]]) >= 2:
                    if replacement == "different_id":
                        row["id"] = "999999"
                    else:
                        row["labels"].pop("seed_build", None)
                    return builder.canonical(list(fake.inventory["instances"].values()))
        return out

    monkeypatch.setattr(builder, "cloud", transport)
    assert builder.main(LIVE) == 1
    assert not _staging_ssh_calls(fake)
    assert replaced_name not in fake.deleted
    assert replaced_name in fake.inventory["instances"]
    assert not fake.inventory["disks"]
    assert len(_staging_meta_calls(fake)) >= 2


def test_dev_disabled_oslogin_registered_static_and_google_ssh_keys(fake):
    args = builder.arguments(LIVE)
    schema = builder.dev_schema()
    assert schema == SCHEMA
    exported_schema, seed = builder.export_dev(args, CREATED)
    assert exported_schema == SCHEMA
    assert seed["metadata"]["source_environment"] == builder.SOURCE
    assert len(fake.dev_ssh_calls) == 3

    # Each Dev SSH call must snapshot VM+project metadata before AND after.
    vm_idx = _dev_vm_describe_indices(fake)
    proj_idx = _dev_project_meta_calls(fake)
    ssh_idx = _dev_ssh_event_indices(fake)
    assert len(vm_idx) == 6
    assert len(proj_idx) == 6
    assert len(ssh_idx) == 3
    for k, s_i in enumerate(ssh_idx):
        assert vm_idx[2 * k] < proj_idx[2 * k] < s_i < vm_idx[2 * k + 1] < proj_idx[2 * k + 1]
    assert not _dev_oslogin_profile_calls(fake)
    assert not any(c[0] == builder.STAGING for c in fake.calls)


@pytest.mark.parametrize("expire_on", [
    "2026-11-09T00:00:01Z",
    "2026-11-09T00:00:01+00:00",
    "2026-11-09T00:00:01+0000",
    "2026-11-09T08:00:01+08:00",
])
def test_dev_disabled_oslogin_accepts_unexpired_google_ssh_key(fake, expire_on):
    payload = json.dumps({"userName": FIXTURE_SSH_USER, "expireOn": expire_on})
    fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [{
        "key": "ssh-keys",
        "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} google-ssh {payload}",
    }]
    assert builder.dev_schema() == SCHEMA
    assert len(fake.dev_ssh_calls) == 1
    assert fake.dev_ssh_calls[0][0] == FIXTURE_SSH_USER


def test_dev_disabled_oslogin_vm_key_and_override_project_true(fake):
    fake.vm["metadata"] = {
        "fingerprint": "dev-vm-fp-2",
        "items": [
            {"key": "enable-oslogin", "value": "FALSE"},
            {"key": "block-project-ssh-keys", "value": "TRUE"},
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} op@workstation"},
        ],
    }
    fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
        {"key": "enable-oslogin", "value": "TRUE"},
        {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{ALT_PUBKEY_LINE}"},
    ]
    assert builder.main(LIVE) == 0
    assert len(fake.dev_ssh_calls) == 2
    assert not _dev_oslogin_profile_calls(fake)


def test_dev_ssh_cli_flags_and_known_hosts_file(fake, monkeypatch, tmp_path):
    kh_file = tmp_path / "known_hosts"
    kh_file.write_text(f"# pinned\n{FIXTURE_KNOWN_HOSTS}\n", encoding="utf-8")
    monkeypatch.delenv("DEV_DEPLOY_SSH_KNOWN_HOSTS", raising=False)
    monkeypatch.delenv("DEV_DEPLOY_SSH_USER", raising=False)
    monkeypatch.delenv("DEV_DEPLOY_SSH_KEY_FILE", raising=False)
    cli = [
        *LIVE,
        "--dev-ssh-user", FIXTURE_SSH_USER,
        "--dev-ssh-key-file", str(fake.key_file),
        "--dev-known-hosts-file", str(kh_file),
    ]
    assert builder.main(cli) == 0
    assert len(fake.dev_ssh_calls) == 2

    # Dry-run rejects Dev SSH flags so offline fixtures stay pure.
    for flag, val in (
        ("--dev-ssh-user", FIXTURE_SSH_USER),
        ("--dev-ssh-key-file", str(fake.key_file)),
        ("--dev-known-hosts-file", str(kh_file)),
    ):
        with pytest.raises(builder.Error, match="dry-run requires only --output"):
            builder.arguments([*DRY, flag, val])


def test_dev_known_hosts_file_and_env_must_agree(fake, tmp_path):
    kh_file = tmp_path / "known_hosts"
    kh_file.write_text(f"{FIXTURE_KNOWN_HOSTS}\n", encoding="utf-8")
    assert builder.main([*LIVE, "--dev-known-hosts-file", str(kh_file)]) == 0

    kh_file.write_text(f"{ALT_KNOWN_HOSTS}\n", encoding="utf-8")
    fake.dev_ssh_calls.clear()
    assert builder.main([*LIVE, "--dev-known-hosts-file", str(kh_file)]) == 1
    assert not fake.dev_ssh_calls


@pytest.mark.parametrize("case", [
    "missing_ssh_keys",
    "other_user_key",
    "other_key_blob",
    "project_key_blocked_by_vm",
    "google_ssh_expired_past",
    "google_ssh_expired_exact_now",
    "google_ssh_malformed_json",
    "google_ssh_missing_expire_on",
    "google_ssh_naive_expire_on",
    "google_ssh_no_payload",
    "invalid_vm_enable_oslogin",
    "invalid_proj_enable_oslogin",
    "invalid_block_project_keys",
    "missing_user_when_oslogin_off",
])
def test_dev_disabled_oslogin_rejects_unregistered_or_expired_key(fake, monkeypatch, case):
    if case == "missing_ssh_keys":
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = []
    elif case == "other_user_key":
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
            {"key": "ssh-keys", "value": f"someone_else:{FIXTURE_PUBKEY_LINE}"}
        ]
    elif case == "other_key_blob":
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{ALT_PUBKEY_LINE}"}
        ]
    elif case == "project_key_blocked_by_vm":
        fake.vm["metadata"]["items"] = [{"key": "block-project-ssh-keys", "value": "TRUE"}]
    elif case == "google_ssh_expired_past":
        payload = json.dumps({"userName": FIXTURE_SSH_USER, "expireOn": "2026-11-08T23:59:59+0000"})
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} google-ssh {payload}"}
        ]
    elif case == "google_ssh_expired_exact_now":
        payload = json.dumps({"userName": FIXTURE_SSH_USER, "expireOn": "2026-11-09T00:00:00Z"})
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} google-ssh {payload}"}
        ]
    elif case == "google_ssh_malformed_json":
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} google-ssh {{bad"}
        ]
    elif case == "google_ssh_missing_expire_on":
        payload = json.dumps({"userName": FIXTURE_SSH_USER})
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} google-ssh {payload}"}
        ]
    elif case == "google_ssh_naive_expire_on":
        payload = json.dumps({"userName": FIXTURE_SSH_USER, "expireOn": "2099-01-01T00:00:00"})
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} google-ssh {payload}"}
        ]
    elif case == "google_ssh_no_payload":
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} google-ssh"}
        ]
    elif case == "invalid_vm_enable_oslogin":
        fake.vm["metadata"]["items"] = [{"key": "enable-oslogin", "value": "1"}]
    elif case == "invalid_proj_enable_oslogin":
        fake.dev_project_metadata["commonInstanceMetadata"]["items"].append(
            {"key": "enable-oslogin", "value": "maybe"}
        )
    elif case == "invalid_block_project_keys":
        fake.vm["metadata"]["items"] = [{"key": "block-project-ssh-keys", "value": "yes"}]
    elif case == "missing_user_when_oslogin_off":
        monkeypatch.delenv("DEV_DEPLOY_SSH_USER", raising=False)

    assert builder.main(LIVE) == 1
    assert not fake.dev_ssh_calls
    assert not _staging_ssh_calls(fake)
    assert not any(fake.inventory.values())


@pytest.mark.parametrize("case", [
    "missing_key_file",
    "world_readable_key_file",
    "symlink_key_file",
    "relative_key_file",
    "empty_key_file",
    "missing_known_hosts",
    "empty_known_hosts",
    "wrong_host_known_hosts",
    "wildcard_known_hosts",
    "negated_known_hosts",
    "revoked_known_hosts",
    "cert_authority_known_hosts",
    "bad_key_blob_known_hosts",
    "conflicting_user_cli_env",
    "conflicting_key_cli_env",
    "invalid_user_chars",
])
def test_dev_ssh_config_validation_fails_closed(fake, monkeypatch, tmp_path, case):
    extra = []
    if case == "missing_key_file":
        monkeypatch.setenv("DEV_DEPLOY_SSH_KEY_FILE", str(tmp_path / "absent"))
    elif case == "world_readable_key_file":
        bad_key = _write_fixture_key(tmp_path, name="bad_key", mode=0o644)
        monkeypatch.setenv("DEV_DEPLOY_SSH_KEY_FILE", str(bad_key))
    elif case == "symlink_key_file":
        link = tmp_path / "key_link"
        link.symlink_to(fake.key_file)
        monkeypatch.setenv("DEV_DEPLOY_SSH_KEY_FILE", str(link))
    elif case == "relative_key_file":
        monkeypatch.setenv("DEV_DEPLOY_SSH_KEY_FILE", "relative/dev_key")
    elif case == "empty_key_file":
        empty = tmp_path / "empty_key"
        empty.write_text("", encoding="utf-8")
        empty.chmod(0o600)
        monkeypatch.setenv("DEV_DEPLOY_SSH_KEY_FILE", str(empty))
    elif case == "missing_known_hosts":
        monkeypatch.delenv("DEV_DEPLOY_SSH_KNOWN_HOSTS", raising=False)
    elif case == "empty_known_hosts":
        monkeypatch.setenv("DEV_DEPLOY_SSH_KNOWN_HOSTS", "")
    elif case == "wrong_host_known_hosts":
        monkeypatch.setenv("DEV_DEPLOY_SSH_KNOWN_HOSTS", f"10.0.0.1 ssh-ed25519 {FIXTURE_HOSTKEY_BLOB}")
    elif case == "wildcard_known_hosts":
        monkeypatch.setenv("DEV_DEPLOY_SSH_KNOWN_HOSTS", f"* ssh-ed25519 {FIXTURE_HOSTKEY_BLOB}")
    elif case == "negated_known_hosts":
        monkeypatch.setenv(
            "DEV_DEPLOY_SSH_KNOWN_HOSTS",
            f"{FIXTURE_KNOWN_HOSTS}\n!10.0.0.1 ssh-ed25519 {ALT_HOSTKEY_BLOB}",
        )
    elif case == "revoked_known_hosts":
        monkeypatch.setenv("DEV_DEPLOY_SSH_KNOWN_HOSTS", f"@revoked {FIXTURE_KNOWN_HOSTS}")
    elif case == "cert_authority_known_hosts":
        monkeypatch.setenv("DEV_DEPLOY_SSH_KNOWN_HOSTS", f"@cert-authority {FIXTURE_KNOWN_HOSTS}")
    elif case == "bad_key_blob_known_hosts":
        monkeypatch.setenv("DEV_DEPLOY_SSH_KNOWN_HOSTS", f"{builder.DEV_SSH_HOST} ssh-ed25519 not-valid-base64!!!")
    elif case == "conflicting_user_cli_env":
        extra = ["--dev-ssh-user", "other_user"]
    elif case == "conflicting_key_cli_env":
        extra = ["--dev-ssh-key-file", str(_write_fixture_key(tmp_path, name="other_key"))]
    elif case == "invalid_user_chars":
        monkeypatch.setenv("DEV_DEPLOY_SSH_USER", "bad user;rm")

    assert builder.main([*LIVE, *extra]) == 1
    assert not fake.dev_ssh_calls
    assert not _staging_ssh_calls(fake)


@pytest.mark.parametrize("mode", ["vm_explicit", "project_inherited"])
@pytest.mark.parametrize("use_explicit_user", [True, False])
@pytest.mark.parametrize("exp_mode", ["permanent", "future_usec"])
def test_dev_enabled_oslogin_uses_iap_ssh_without_key_registration(
    fake, monkeypatch, mode, use_explicit_user, exp_mode,
):
    if mode == "vm_explicit":
        fake.vm["metadata"]["items"] = [{"key": "enable-oslogin", "value": "TRUE"}]
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
            {"key": "enable-oslogin", "value": "FALSE"}
        ]
    else:
        fake.vm["metadata"].pop("items", None)
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
            {"key": "enable-oslogin", "value": "true"}
        ]
    if exp_mode == "future_usec":
        future_usec = str(int(CREATED.timestamp()) * 1_000_000 + 1)
        fake.dev_oslogin_profile["sshPublicKeys"] = {
            "fp1": {"key": FIXTURE_PUBKEY_LINE, "expirationTimeUsec": future_usec}
        }
    if not use_explicit_user:
        monkeypatch.delenv("DEV_DEPLOY_SSH_USER", raising=False)

    assert builder.main(LIVE) == 0
    assert len(fake.dev_ssh_calls) == 2
    assert all(call[0] == FIXTURE_SSH_USER for call in fake.dev_ssh_calls)
    assert len(_dev_oslogin_profile_calls(fake)) == 2
    assert len(_dev_vm_describe_indices(fake)) == 4
    assert len(_dev_project_meta_calls(fake)) == 4


@pytest.mark.parametrize("case", [
    "missing_key",
    "expired_usec",
    "exact_now_usec",
    "malformed_usec",
    "bool_usec",
    "describe_profile_error",
    "posix_user_mismatch",
    "no_primary_posix_user",
])
def test_dev_enabled_oslogin_rejects_missing_or_expired_key(fake, monkeypatch, case):
    fake.vm["metadata"]["items"] = [{"key": "enable-oslogin", "value": "TRUE"}]
    if case == "missing_key":
        fake.dev_oslogin_profile["sshPublicKeys"] = {"fp1": {"key": ALT_PUBKEY_LINE}}
    elif case == "expired_usec":
        past_usec = str(int(CREATED.timestamp()) * 1_000_000 - 1)
        fake.dev_oslogin_profile["sshPublicKeys"] = {
            "fp1": {"key": FIXTURE_PUBKEY_LINE, "expirationTimeUsec": past_usec}
        }
    elif case == "exact_now_usec":
        now_usec = str(int(CREATED.timestamp()) * 1_000_000)
        fake.dev_oslogin_profile["sshPublicKeys"] = {
            "fp1": {"key": FIXTURE_PUBKEY_LINE, "expirationTimeUsec": now_usec}
        }
    elif case == "malformed_usec":
        fake.dev_oslogin_profile["sshPublicKeys"] = {
            "fp1": {"key": FIXTURE_PUBKEY_LINE, "expirationTimeUsec": "not-a-number"}
        }
    elif case == "bool_usec":
        fake.dev_oslogin_profile["sshPublicKeys"] = {
            "fp1": {"key": FIXTURE_PUBKEY_LINE, "expirationTimeUsec": True}
        }
    elif case == "describe_profile_error":
        def transport(project, *args, data=b"", **kwargs):
            if project == builder.DEV and args[:3] == ("compute", "os-login", "describe-profile"):
                raise subprocess.CalledProcessError(1, ["gcloud"])
            return fake(project, *args, data=data, **kwargs)

        monkeypatch.setattr(builder, "cloud", transport)
    elif case == "posix_user_mismatch":
        fake.dev_oslogin_profile["posixAccounts"] = [
            {"primary": True, "username": "other_linux_user", "operatingSystemType": "LINUX"}
        ]
    elif case == "no_primary_posix_user":
        monkeypatch.delenv("DEV_DEPLOY_SSH_USER", raising=False)
        fake.dev_oslogin_profile["posixAccounts"] = [
            {"primary": False, "username": FIXTURE_SSH_USER, "operatingSystemType": "LINUX"}
        ]

    assert builder.main(LIVE) == 1
    assert not fake.dev_ssh_calls
    assert not _staging_ssh_calls(fake)
    assert not any(fake.inventory.values())


@pytest.mark.parametrize("case", [
    "wrong_vm_id",
    "wrong_vm_name",
    "wrong_self_link",
    "vm_not_running",
    "missing_vm_metadata",
    "missing_vm_fingerprint",
    "wrong_project_name",
    "missing_project_common",
    "missing_project_fingerprint",
])
def test_dev_metadata_identity_checks_block_before_ssh(fake, case):
    if case == "wrong_vm_id":
        fake.vm["id"] = "999"
    elif case == "wrong_vm_name":
        fake.vm["name"] = "other-vm"
    elif case == "wrong_self_link":
        fake.vm["selfLink"] = builder.resource_link(builder.STAGING, "instances", builder.VM)
    elif case == "vm_not_running":
        fake.vm["status"] = "STOPPING"
    elif case == "missing_vm_metadata":
        fake.vm.pop("metadata", None)
    elif case == "missing_vm_fingerprint":
        fake.vm["metadata"].pop("fingerprint", None)
    elif case == "wrong_project_name":
        fake.dev_project_metadata["name"] = builder.STAGING
    elif case == "missing_project_common":
        fake.dev_project_metadata.pop("commonInstanceMetadata", None)
    elif case == "missing_project_fingerprint":
        fake.dev_project_metadata["commonInstanceMetadata"].pop("fingerprint", None)

    assert builder.main(LIVE) == 1
    assert not fake.dev_ssh_calls
    assert not _staging_ssh_calls(fake)
    assert not any(fake.inventory.values())


@pytest.mark.parametrize("drift_target", ["vm_fp", "vm_items", "proj_fp", "proj_items"])
@pytest.mark.parametrize("ssh_fails", [False, True])
def test_dev_metadata_drift_during_ssh_fails_closed(fake, drift_target, ssh_fails):
    def hook(call):
        if drift_target == "vm_fp":
            fake.vm["metadata"]["fingerprint"] = "dev-vm-fp-drifted"
        elif drift_target == "vm_items":
            fake.vm["metadata"]["items"] = [{"key": "serial-port-enable", "value": "TRUE"}]
        elif drift_target == "proj_fp":
            fake.dev_project_metadata["commonInstanceMetadata"]["fingerprint"] = "dev-proj-fp-drifted"
        elif drift_target == "proj_items":
            fake.dev_project_metadata["commonInstanceMetadata"]["items"].append(
                {"key": "extra", "value": "1"}
            )
        if ssh_fails:
            raise subprocess.CalledProcessError(255, ["ssh"])
        return None

    fake.dev_ssh_hook = hook
    with pytest.raises(builder.Error, match="Dev metadata changed"):
        builder.dev_schema()
    assert len(fake.dev_ssh_calls) == 1
    assert len(_dev_vm_describe_indices(fake)) == 2
    assert len(_dev_project_meta_calls(fake)) == 2


@pytest.mark.parametrize("case", [
    "key_removed",
    "key_expired",
    "block_project_keys_flipped",
    "oslogin_flipped_on_without_key",
    "vm_status_changed",
])
def test_dev_state_change_before_second_ssh_blocks_second_ssh(fake, case):
    def hook(call):
        if case == "key_removed":
            fake.dev_project_metadata["commonInstanceMetadata"]["items"] = []
        elif case == "key_expired":
            payload = json.dumps({"userName": FIXTURE_SSH_USER, "expireOn": "2026-11-08T23:59:59Z"})
            fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
                {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} google-ssh {payload}"}
            ]
        elif case == "block_project_keys_flipped":
            fake.vm["metadata"]["items"] = [{"key": "block-project-ssh-keys", "value": "TRUE"}]
        elif case == "oslogin_flipped_on_without_key":
            fake.vm["metadata"]["items"] = [{"key": "enable-oslogin", "value": "TRUE"}]
            fake.dev_oslogin_profile["sshPublicKeys"] = {}
        elif case == "vm_status_changed":
            fake.vm["status"] = "STOPPING"
        return None

    # First call (pg_dump) sees metadata unchanged during call 1, so export_dev
    # fails before the second call (psql).
    def second_check_hook(call):
        if len(fake.dev_ssh_calls) == 1:
            return None
        pytest.fail("second Dev SSH call must be blocked")

    fake.dev_ssh_hook = second_check_hook
    original_snapshot = builder.dev_metadata_snapshot
    snapshots = 0

    def snapshot_after_first_call():
        nonlocal snapshots
        snapshots += 1
        if snapshots == 3:
            hook(None)
        return original_snapshot()

    saved = builder.dev_metadata_snapshot
    try:
        builder.dev_metadata_snapshot = snapshot_after_first_call
        assert builder.main(LIVE) == 1
    finally:
        builder.dev_metadata_snapshot = saved
    assert len(fake.dev_ssh_calls) == 1
    assert "pg_dump" in fake.dev_ssh_calls[0][3]
    assert not _staging_ssh_calls(fake)
    assert not any(fake.inventory.values())


def test_schema_mismatch_stops_before_sample_psql(fake):
    assert builder.main([*LIVE, "--schema-sha256", "sha256:" + "0" * 64]) == 1
    assert len(fake.dev_ssh_calls) == 1
    assert "pg_dump" in fake.dev_ssh_calls[0][3]
    assert not _staging_ssh_calls(fake)
    assert not any(fake.inventory.values())


def test_staging_ssh_rejects_dev_and_arbitrary_hosts(fake):
    for bad_host in (builder.VM, "prod-host", "stg-seed-short"):
        with pytest.raises(builder.Error, match="unexpected staging SSH target"):
            builder.staging_ssh(bad_host, builder.VM_ID, "true")
    assert not fake.calls


def _dev_vm_doc(*, items=None, include_metadata=True, status="RUNNING", fingerprint="dev-vm-fp-e2e"):
    doc = {
        "id": builder.VM_ID,
        "status": status,
        "name": builder.VM,
        "selfLink": builder.resource_link(builder.DEV, "instances", builder.VM),
    }
    if include_metadata:
        meta = {"fingerprint": fingerprint}
        if items is not None:
            meta["items"] = items
        doc["metadata"] = meta
    return doc


def _dev_project_doc(*, items=None, fingerprint="dev-proj-fp-e2e"):
    common = {"fingerprint": fingerprint, "kind": "compute#metadata"}
    if items is not None:
        common["items"] = items
    return {"name": builder.DEV, "commonInstanceMetadata": common}


def _setup_fake_binaries(
    tmp_path,
    monkeypatch,
    *,
    dev_vm_seq,
    dev_project_seq,
    dev_oslogin_profile=None,
    server_host_key=FIXTURE_KNOWN_HOSTS,
    remote_instance_id=builder.VM_ID,
    drift_on_ssh=None,
    fail_tunnel=False,
    fail_ssh=False,
    set_user_env=True,
    swap_key_before_pg_dump_returns=False,
    swap_key_during_vm_describe=False,
):
    key_file = _write_fixture_key(tmp_path)
    monkeypatch.setenv("DEV_DEPLOY_SSH_KEY_FILE", str(key_file))
    monkeypatch.setenv("DEV_DEPLOY_SSH_KNOWN_HOSTS", FIXTURE_KNOWN_HOSTS)
    if set_user_env:
        monkeypatch.setenv("DEV_DEPLOY_SSH_USER", FIXTURE_SSH_USER)

    state_file = tmp_path / "state.json"
    log_file = tmp_path / "invocations.jsonl"
    state_file.write_text(json.dumps({
        "next_id": 100,
        "inventory": {"snapshots": {}, "disks": {}, "instances": {}},
        "disk_name": None,
        "disk_id": None,
        "disk_link": None,
        "dev_vm_idx": 0,
        "dev_project_idx": 0,
        "dev_vm_seq": dev_vm_seq,
        "dev_project_seq": dev_project_seq,
        "drifted": False,
    }))

    fake_gcloud = tmp_path / "gcloud"
    fake_gcloud.write_text(f"""#!{sys.executable}
import json
from pathlib import Path
import sys

DEV = {builder.DEV!r}
VM = {builder.VM!r}
STAGING = {builder.STAGING!r}
ZONE = {builder.ZONE!r}
EVENTS = {builder.EVENTS!r}
METADATA = {builder.METADATA!r}
SCHEMA = {SCHEMA.decode()!r}
OSLOGIN_PROFILE = {dev_oslogin_profile!r}
FAIL_TUNNEL = {fail_tunnel!r}
DRIFT_ON_SSH = {drift_on_ssh!r}
KEY_FILE = {str(key_file)!r}
ALT_PRIVATE_KEY_TEXT = {ALT_PRIVATE_KEY_TEXT!r}
SWAP_KEY_DURING_VM_DESCRIBE = {swap_key_during_vm_describe!r}
CATALOG = {{EVENTS: {{"event_id": "text"}}, "other.empty": {{"id": "text"}}}}
ROWS = [{{"event_id": "seed-17"}}]

state_path = Path({str(state_file)!r})
log_path = Path({str(log_file)!r})
argv = sys.argv[1:]
stdin_data = sys.stdin.buffer.read()

with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "gcloud", "argv": argv, "stdin_len": len(stdin_data)}}) + "\\n")

assert len(argv) >= 2 and argv[0].startswith("--project=") and argv[1] == "--quiet", argv
project = argv[0].split("=", 1)[1]
args = argv[2:]

def canonical(val):
    return json.dumps(val, sort_keys=True, separators=(",", ":")).encode()

def resource_link(proj, kind, name):
    loc = "global" if kind == "snapshots" else f"zones/{{ZONE}}"
    return f"https://www.googleapis.com/compute/v1/projects/{{proj}}/{{loc}}/{{kind}}/{{name}}"

def next_entry(seq_key, idx_key):
    seq = state[seq_key]
    idx = state[idx_key]
    entry = seq[min(idx, len(seq) - 1)]
    state[idx_key] = idx + 1
    state_path.write_text(json.dumps(state))
    return entry

state = json.loads(state_path.read_text())

if project == DEV:
    if args[:3] == ["compute", "instances", "describe"]:
        entry = next_entry("dev_vm_seq", "dev_vm_idx")
        if SWAP_KEY_DURING_VM_DESCRIBE and state["dev_vm_idx"] == 1:
            Path(KEY_FILE).write_text(ALT_PRIVATE_KEY_TEXT, encoding="utf-8")
        if "error" in entry:
            sys.exit(entry["error"])
        doc = dict(entry)
        if state["drifted"] and DRIFT_ON_SSH == "vm":
            doc["metadata"] = dict(doc.get("metadata", {{}}))
            doc["metadata"]["fingerprint"] = "dev-vm-fp-drifted"
        sys.stdout.buffer.write(canonical(doc))
    elif args[:3] == ["compute", "project-info", "describe"]:
        entry = next_entry("dev_project_seq", "dev_project_idx")
        if "error" in entry:
            sys.exit(entry["error"])
        doc = dict(entry)
        if state["drifted"] and DRIFT_ON_SSH == "project":
            doc["commonInstanceMetadata"] = dict(doc.get("commonInstanceMetadata", {{}}))
            doc["commonInstanceMetadata"]["fingerprint"] = "dev-proj-fp-drifted"
        sys.stdout.buffer.write(canonical(doc))
    elif args[:3] == ["compute", "os-login", "describe-profile"]:
        assert OSLOGIN_PROFILE is not None
        sys.stdout.buffer.write(canonical(OSLOGIN_PROFILE))
    elif args[:5] == ["compute", "start-iap-tunnel", VM, "22", "--listen-on-stdin"]:
        assert f"--zone={{ZONE}}" in args
        if FAIL_TUNNEL:
            sys.exit(1)
        sys.stdout.write("TUNNEL_OK")
    else:
        raise AssertionError(f"unexpected dev args: {{args}}")
elif project == STAGING:
    if args[0] == "secrets":
        sys.stdout.buffer.write(b"fixture-password")
    elif args[:3] == ["compute", "project-info", "describe"]:
        sys.stdout.buffer.write(canonical({{
            "name": STAGING,
            "commonInstanceMetadata": {{"fingerprint": "fp-e2e-1", "kind": "compute#metadata"}},
        }}))
    elif args[:2] == ["compute", "ssh"]:
        cmd = args[-1]
        if "row_to_json" in cmd or b"row_to_json" in stdin_data:
            sys.stdout.buffer.write(canonical({{EVENTS: ROWS, "other.empty": []}}))
        elif b"information_schema" in stdin_data:
            sys.stdout.buffer.write(canonical(CATALOG))
        elif METADATA in cmd:
            sys.stdout.buffer.write(stdin_data)
    else:
        kind, verb = args[1], args[2]
        group = state["inventory"][kind]
        if verb == "list":
            sys.stdout.buffer.write(canonical(list(group.values())))
        elif verb == "delete":
            del group[args[3]]
            state_path.write_text(json.dumps(state))
        elif verb == "create":
            name = args[3]
            state["next_id"] += 1
            rid = str(state["next_id"])
            labels_raw = next(a.split("=", 1)[1] for a in args if a.startswith("--labels="))
            row = {{
                "id": rid,
                "name": name,
                "selfLink": resource_link(STAGING, kind, name),
                "labels": dict(p.split("=", 1) for p in labels_raw.split(",")),
            }}
            if kind == "disks" and name.endswith("-data"):
                state["disk_name"] = name
                state["disk_id"] = rid
                state["disk_link"] = row["selfLink"]
            elif kind == "instances":
                meta_raw = next(a.split("=", 1)[1] for a in args if a.startswith("--metadata="))
                row["metadata"] = {{
                    "fingerprint": "vm-fp-e2e",
                    "items": [{{"key": k, "value": v}} for p in meta_raw.split(",")
                              for k, v in [p.split("=", 1)]],
                }}
                row["disks"] = [
                    {{"deviceName": "boot", "boot": True}},
                    {{"deviceName": "staging-data", "source": state["disk_link"], "boot": False}},
                ]
            elif kind == "snapshots":
                row.update(status="READY", sourceDiskId=state["disk_id"], sourceDisk=state["disk_link"])
            group[name] = row
            state_path.write_text(json.dumps(state))
        else:
            raise AssertionError(f"unexpected staging args: {{args}}")
else:
    raise AssertionError(f"unexpected project: {{project}}")
""")
    fake_gcloud.chmod(0o755)

    fake_keygen = tmp_path / "ssh-keygen"
    fake_keygen.write_text(f"""#!{sys.executable}
import json
from pathlib import Path
import stat
import sys

log_path = Path({str(log_file)!r})
argv = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "ssh-keygen", "argv": argv}}) + "\\n")
assert len(argv) == 5 and argv[:4] == ["-y", "-P", "", "-f"], argv
key_path = Path(argv[4])
assert stat.S_IMODE(key_path.stat().st_mode) == 0o600, stat.S_IMODE(key_path.stat().st_mode)
text = key_path.read_text(encoding="utf-8")
if text == {FIXTURE_PRIVATE_KEY_TEXT!r}:
    sys.stdout.write({FIXTURE_PUBKEY_LINE!r} + "\\n")
elif text == {ALT_PRIVATE_KEY_TEXT!r}:
    sys.stdout.write({ALT_PUBKEY_LINE!r} + "\\n")
else:
    sys.exit(1)
""")
    fake_keygen.chmod(0o755)

    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text(f"""#!{sys.executable}
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys

DEV = {builder.DEV!r}
VM = {builder.VM!r}
DEV_SSH_HOST = {builder.DEV_SSH_HOST!r}
SERVER_HOST_KEY = {server_host_key!r}
REMOTE_INSTANCE_ID = {remote_instance_id!r}
DRIFT_ON_SSH = {drift_on_ssh!r}
FAIL_SSH = {fail_ssh!r}
KEY_FILE = {str(key_file)!r}
FIXTURE_PRIVATE_KEY_TEXT = {FIXTURE_PRIVATE_KEY_TEXT!r}
ALT_PRIVATE_KEY_TEXT = {ALT_PRIVATE_KEY_TEXT!r}
SWAP_KEY_BEFORE_PG_DUMP_RETURNS = {swap_key_before_pg_dump_returns!r}
SCHEMA = {SCHEMA.decode()!r}
EVENTS = {builder.EVENTS!r}
CATALOG = {{EVENTS: {{"event_id": "text"}}, "other.empty": {{"id": "text"}}}}
ROWS = [{{"event_id": "seed-17"}}]

state_path = Path({str(state_file)!r})
log_path = Path({str(log_file)!r})
argv = sys.argv[1:]
stdin_data = sys.stdin.buffer.read()

with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "ssh", "argv": argv, "stdin_len": len(stdin_data)}}) + "\\n")

# Verify hardened OpenSSH options.
assert "-F" in argv and argv[argv.index("-F") + 1] == "/dev/null", argv
assert "-i" in argv, argv
staged_key = Path(argv[argv.index("-i") + 1])
assert staged_key != Path(KEY_FILE), staged_key
assert stat.S_IMODE(staged_key.stat().st_mode) == 0o600, stat.S_IMODE(staged_key.stat().st_mode)
if staged_key.read_text(encoding="utf-8") != FIXTURE_PRIVATE_KEY_TEXT:
    sys.stderr.write("Unverified key passed to ssh\\n")
    sys.exit(255)
assert "-T" in argv
opts = [argv[i + 1] for i, a in enumerate(argv) if a == "-o"]
for required in (
    "BatchMode=yes",
    "IdentitiesOnly=yes",
    "StrictHostKeyChecking=yes",
    "GlobalKnownHostsFile=/dev/null",
    f"HostKeyAlias={{DEV_SSH_HOST}}",
    "CheckHostIP=no",
    "ForwardAgent=no",
    "ForwardX11=no",
    "PermitLocalCommand=no",
    "ControlMaster=no",
    "ControlPath=none",
):
    assert required in opts, (required, opts)

kh_opt = next(o for o in opts if o.startswith("UserKnownHostsFile="))
kh_path = Path(kh_opt.split("=", 1)[1])
assert stat.S_IMODE(kh_path.stat().st_mode) == 0o600
kh_lines = [ln.strip() for ln in kh_path.read_text(encoding="utf-8").splitlines() if ln.strip()]

proxy_opt = next(o for o in opts if o.startswith("ProxyCommand="))
proxy_cmd = proxy_opt.split("=", 1)[1]
proxy_res = subprocess.run(shlex.split(proxy_cmd), capture_output=True, text=True, env=os.environ)

if DRIFT_ON_SSH:
    state = json.loads(state_path.read_text())
    state["drifted"] = True
    state_path.write_text(json.dumps(state))

if proxy_res.returncode != 0:
    sys.exit(proxy_res.returncode)
assert proxy_res.stdout == "TUNNEL_OK"

if SERVER_HOST_KEY not in kh_lines:
    sys.stderr.write("Host key verification failed\\n")
    sys.exit(255)

sep = argv.index("--")
target = argv[sep + 1]
remote_cmd = argv[sep + 2]
assert target.endswith(f"@{{DEV_SSH_HOST}}"), target
assert f'test "$(meta project/project-id)" = {{DEV}}' in remote_cmd
assert f'test "$(meta instance/name)" = {{VM}}' in remote_cmd
assert f'test "$(meta instance/id)" = {builder.VM_ID}' in remote_cmd
if REMOTE_INSTANCE_ID != {builder.VM_ID!r}:
    sys.exit(1)

if FAIL_SSH:
    sys.exit(255)

if "pg_dump" in remote_cmd:
    if SWAP_KEY_BEFORE_PG_DUMP_RETURNS:
        Path(KEY_FILE).write_text(ALT_PRIVATE_KEY_TEXT, encoding="utf-8")
    sys.stdout.buffer.write(SCHEMA.encode())
else:
    assert b"READ ONLY" in stdin_data and b"LIMIT 20" in stdin_data
    raw = (
        json.dumps(CATALOG, sort_keys=True, separators=(",", ":")).encode()
        + b"\\n"
        + json.dumps(ROWS, sort_keys=True, separators=(",", ":")).encode()
    )
    sys.stdout.buffer.write(raw)
""")
    fake_ssh.chmod(0o755)

    monkeypatch.setattr(builder.subprocess, "run", run)
    monkeypatch.setenv("PATH", str(tmp_path))
    return state_file, log_file


def _read_invocations(log_file):
    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("scenario", [
    "oslogin_disabled_static_key",
    "oslogin_disabled_google_ssh_key",
    "oslogin_enabled_vm_explicit",
    "oslogin_enabled_project_inherited",
])
def test_end_to_end_with_fake_gcloud_and_ssh(tmp_path, monkeypatch, scenario):
    dev_oslogin_profile = None
    if scenario == "oslogin_disabled_static_key":
        dev_vm_seq = [_dev_vm_doc()]
        dev_project_seq = [_dev_project_doc(items=[
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE}"}
        ])]
    elif scenario == "oslogin_disabled_google_ssh_key":
        payload = json.dumps({"userName": FIXTURE_SSH_USER, "expireOn": "2026-11-10T00:00:00+0000"})
        dev_vm_seq = [_dev_vm_doc()]
        dev_project_seq = [_dev_project_doc(items=[
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} google-ssh {payload}"}
        ])]
    else:
        if scenario == "oslogin_enabled_vm_explicit":
            dev_vm_seq = [_dev_vm_doc(items=[{"key": "enable-oslogin", "value": "TRUE"}])]
            dev_project_seq = [_dev_project_doc()]
        else:
            dev_vm_seq = [_dev_vm_doc()]
            dev_project_seq = [_dev_project_doc(items=[{"key": "enable-oslogin", "value": "TRUE"}])]
        dev_oslogin_profile = {
            "posixAccounts": [{"primary": True, "username": FIXTURE_SSH_USER, "operatingSystemType": "LINUX"}],
            "sshPublicKeys": {"fp1": {"key": FIXTURE_PUBKEY_LINE}},
        }

    state_file, log_file = _setup_fake_binaries(
        tmp_path,
        monkeypatch,
        dev_vm_seq=dev_vm_seq,
        dev_project_seq=dev_project_seq,
        dev_oslogin_profile=dev_oslogin_profile,
    )

    assert builder.dev_schema() == SCHEMA
    assert builder.main(LIVE) == 0

    records = _read_invocations(log_file)
    gcloud_calls = [r["argv"] for r in records if r["tool"] == "gcloud"]
    ssh_calls = [r["argv"] for r in records if r["tool"] == "ssh"]
    assert len(ssh_calls) == 3  # 1 standalone dev_schema + 2 in main(LIVE)

    forbidden = {"add-metadata", "remove-metadata", "set-metadata"}
    for argv in gcloud_calls:
        assert not any(arg in forbidden for arg in argv)
        assert "fixture-password" not in str(argv)
        if argv[0] == f"--project={builder.DEV}":
            assert argv[2:4] != ["compute", "ssh"]
            assert not any("ssh-key-expire-after" in a for a in argv)

    dev_tunnels = [
        argv for argv in gcloud_calls
        if argv[0] == f"--project={builder.DEV}" and argv[2:4] == ["compute", "start-iap-tunnel"]
    ]
    assert len(dev_tunnels) == 3

    staging_ssh = [
        argv for argv in gcloud_calls
        if argv[0] == f"--project={builder.STAGING}" and argv[2:4] == ["compute", "ssh"]
    ]
    assert len(staging_ssh) >= 3
    for argv in staging_ssh:
        assert "--tunnel-through-iap" in argv
        assert "--ssh-key-expire-after=30m" in argv

    vm_creates = [
        argv for argv in gcloud_calls
        if argv[0] == f"--project={builder.STAGING}" and argv[2:5] == ["compute", "instances", "create"]
    ]
    assert len(vm_creates) == 1
    assert "--metadata=enable-oslogin=TRUE,block-project-ssh-keys=TRUE" in vm_creates[0]

    staging_meta = [
        i for i, argv in enumerate(gcloud_calls)
        if argv == [f"--project={builder.STAGING}", "--quiet", "compute", "project-info", "describe", "--format=json"]
    ]
    assert len(staging_meta) == 2

    final_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert not final_state["inventory"]["disks"]
    assert not final_state["inventory"]["instances"]
    assert list(final_state["inventory"]["snapshots"]) == [NAME]


@pytest.mark.parametrize("scenario", [
    "oslogin_disabled_unregistered",
    "oslogin_disabled_expired",
    "oslogin_enabled_unregistered",
    "oslogin_enabled_expired",
])
def test_fake_binaries_block_unregistered_or_expired_dev_key(tmp_path, monkeypatch, scenario):
    dev_oslogin_profile = None
    if scenario == "oslogin_disabled_unregistered":
        dev_vm_seq = [_dev_vm_doc()]
        dev_project_seq = [_dev_project_doc(items=[])]
    elif scenario == "oslogin_disabled_expired":
        payload = json.dumps({"userName": FIXTURE_SSH_USER, "expireOn": "2026-11-08T00:00:00Z"})
        dev_vm_seq = [_dev_vm_doc()]
        dev_project_seq = [_dev_project_doc(items=[
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} google-ssh {payload}"}
        ])]
    elif scenario == "oslogin_enabled_unregistered":
        dev_vm_seq = [_dev_vm_doc(items=[{"key": "enable-oslogin", "value": "TRUE"}])]
        dev_project_seq = [_dev_project_doc()]
        dev_oslogin_profile = {
            "posixAccounts": [{"primary": True, "username": FIXTURE_SSH_USER, "operatingSystemType": "LINUX"}],
            "sshPublicKeys": {},
        }
    else:
        dev_vm_seq = [_dev_vm_doc(items=[{"key": "enable-oslogin", "value": "TRUE"}])]
        dev_project_seq = [_dev_project_doc()]
        dev_oslogin_profile = {
            "posixAccounts": [{"primary": True, "username": FIXTURE_SSH_USER, "operatingSystemType": "LINUX"}],
            "sshPublicKeys": {"fp1": {"key": FIXTURE_PUBKEY_LINE, "expirationTimeUsec": "1"}},
        }

    _, log_file = _setup_fake_binaries(
        tmp_path,
        monkeypatch,
        dev_vm_seq=dev_vm_seq,
        dev_project_seq=dev_project_seq,
        dev_oslogin_profile=dev_oslogin_profile,
    )

    with pytest.raises(builder.Error):
        builder.dev_schema()
    assert builder.main(LIVE) == 1

    records = _read_invocations(log_file)
    assert not [r for r in records if r["tool"] == "ssh"]
    gcloud_calls = [r["argv"] for r in records if r["tool"] == "gcloud"]
    assert not [
        argv for argv in gcloud_calls
        if argv[0] == f"--project={builder.DEV}" and argv[2:4] in (
            ["compute", "ssh"], ["compute", "start-iap-tunnel"]
        )
    ]
    assert not [
        argv for argv in gcloud_calls
        if argv[0] == f"--project={builder.STAGING}" and (
            argv[2:4] == ["compute", "ssh"] or (len(argv) >= 5 and argv[4] == "create")
        )
    ]


@pytest.mark.parametrize("failure_mode,kwargs", [
    ("host_key_mismatch", {"server_host_key": ALT_KNOWN_HOSTS}),
    ("remote_instance_id_mismatch", {"remote_instance_id": "1111111111111111111"}),
    ("vm_metadata_drift_on_success", {"drift_on_ssh": "vm", "fail_ssh": False}),
    ("project_metadata_drift_on_failure", {"drift_on_ssh": "project", "fail_ssh": True}),
    ("iap_tunnel_failure", {"fail_tunnel": True}),
])
def test_fake_binaries_enforce_host_identity_and_metadata_fingerprint(
    tmp_path, monkeypatch, failure_mode, kwargs,
):
    _, log_file = _setup_fake_binaries(
        tmp_path,
        monkeypatch,
        dev_vm_seq=[_dev_vm_doc()],
        dev_project_seq=[_dev_project_doc(items=[
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE}"}
        ])],
        **kwargs,
    )

    assert builder.main(LIVE) == 1

    records = _read_invocations(log_file)
    gcloud_calls = [r["argv"] for r in records if r["tool"] == "gcloud"]
    dev_vm_describes = [
        argv for argv in gcloud_calls
        if argv[0] == f"--project={builder.DEV}" and argv[2:5] == ["compute", "instances", "describe"]
    ]
    dev_proj_describes = [
        argv for argv in gcloud_calls
        if argv[0] == f"--project={builder.DEV}" and argv[2:5] == ["compute", "project-info", "describe"]
    ]
    # Both before and after Dev metadata snapshots must run even on failure.
    assert len(dev_vm_describes) == 2
    assert len(dev_proj_describes) == 2
    assert not [
        argv for argv in gcloud_calls
        if argv[0] == f"--project={builder.STAGING}" and (
            argv[2:4] == ["compute", "ssh"] or (len(argv) >= 5 and argv[4] == "create")
        )
    ]


def test_now_preserves_utc_microseconds(monkeypatch):
    sample = datetime(2026, 11, 9, 0, 0, 0, 800_000, tzinfo=timezone.utc)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is timezone.utc
            return sample

    monkeypatch.setattr(builder, "datetime", FixedDatetime)
    result = _REAL_NOW()
    assert result == sample
    assert result.microsecond == 800_000
    assert result.tzinfo is timezone.utc


@pytest.mark.parametrize("expire_on,should_accept", [
    ("2026-11-09T00:00:00.500+00:00", False),
    ("2026-11-09T00:00:00.500Z", False),
    ("2026-11-09T00:00:00.800Z", False),
    ("2026-11-09T00:00:00.800001Z", True),
])
def test_dev_metadata_expire_on_enforces_subsecond_utc_precision(
    fake, monkeypatch, expire_on, should_accept,
):
    clock = datetime(2026, 11, 9, 0, 0, 0, 800_000, tzinfo=timezone.utc)
    monkeypatch.setattr(builder, "now", lambda: clock)
    payload = json.dumps({"userName": FIXTURE_SSH_USER, "expireOn": expire_on})
    fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [{
        "key": "ssh-keys",
        "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} google-ssh {payload}",
    }]
    if should_accept:
        assert builder.dev_schema() == SCHEMA
        assert len(fake.dev_ssh_calls) == 1
    else:
        with pytest.raises(builder.Error, match="Dev SSH key is expired"):
            builder.dev_schema()
        assert not fake.dev_ssh_calls
        assert builder.main(LIVE) == 1
        assert not fake.dev_ssh_calls


def test_dev_oslogin_expiry_sampled_after_describe_profile_with_subsecond_precision(fake, monkeypatch):
    # Case 1 (exact Codex repro): key expires at 00:00:01; clock starts at 00:00:00.800
    # and advances to 00:00:02.800 during os-login describe-profile.
    t_before = datetime(2026, 11, 9, 0, 0, 0, 800_000, tzinfo=timezone.utc)
    t_after = datetime(2026, 11, 9, 0, 0, 2, 800_000, tzinfo=timezone.utc)
    current = {"now": t_before}
    monkeypatch.setattr(builder, "now", lambda: current["now"])
    fake.vm["metadata"]["items"] = [{"key": "enable-oslogin", "value": "TRUE"}]
    exp_usec = str(int((CREATED + timedelta(seconds=1)).timestamp()) * 1_000_000)
    fake.dev_oslogin_profile["sshPublicKeys"] = {
        "fp1": {"key": FIXTURE_PUBKEY_LINE, "expirationTimeUsec": exp_usec}
    }

    def advance_on_profile(project, *args, data=b"", **kwargs):
        out = fake(project, *args, data=data, **kwargs)
        if project == builder.DEV and args == ("compute", "os-login", "describe-profile", "--format=json"):
            current["now"] = t_after
        return out

    monkeypatch.setattr(builder, "cloud", advance_on_profile)
    with pytest.raises(builder.Error, match="Dev OS Login SSH key is expired"):
        builder.dev_schema()
    assert not fake.dev_ssh_calls
    current["now"] = t_before
    assert builder.main(LIVE) == 1
    assert not fake.dev_ssh_calls

    # Case 2: sub-second OS Login expiry evaluated with full microsecond precision.
    monkeypatch.setattr(builder, "cloud", fake)
    current["now"] = t_before
    base_usec = int(CREATED.timestamp()) * 1_000_000
    for usec in (base_usec + 500_000, base_usec + 800_000):
        fake.dev_oslogin_profile["sshPublicKeys"] = {
            "fp1": {"key": FIXTURE_PUBKEY_LINE, "expirationTimeUsec": str(usec)}
        }
        with pytest.raises(builder.Error, match="Dev OS Login SSH key is expired"):
            builder.dev_schema()
        assert not fake.dev_ssh_calls
    fake.dev_oslogin_profile["sshPublicKeys"] = {
        "fp1": {"key": FIXTURE_PUBKEY_LINE, "expirationTimeUsec": str(base_usec + 800_001)}
    }
    assert builder.dev_schema() == SCHEMA
    assert len(fake.dev_ssh_calls) == 1

    # Case 3: OS Login disabled with metadata expireOn at 00:00:01Z; clock advances
    # from 00:00:00.800 to 00:00:02.800 during project-info describe.
    fake.dev_ssh_calls.clear()
    fake.vm["metadata"]["items"] = [{"key": "enable-oslogin", "value": "FALSE"}]
    payload = json.dumps({"userName": FIXTURE_SSH_USER, "expireOn": "2026-11-09T00:00:01Z"})
    fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [{
        "key": "ssh-keys",
        "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE} google-ssh {payload}",
    }]
    current["now"] = t_before

    def advance_on_project_info(project, *args, data=b"", **kwargs):
        out = fake(project, *args, data=data, **kwargs)
        if project == builder.DEV and args == ("compute", "project-info", "describe", "--format=json"):
            current["now"] = t_after
        return out

    monkeypatch.setattr(builder, "cloud", advance_on_project_info)
    with pytest.raises(builder.Error, match="Dev SSH key is expired"):
        builder.dev_schema()
    assert not fake.dev_ssh_calls
    current["now"] = t_before
    assert builder.main(LIVE) == 1
    assert not fake.dev_ssh_calls


@pytest.mark.parametrize("mutation", [
    "replace_with_alt_key_file",
    "read_public_key_returns_alt",
    "chmod_world_readable",
    "replace_with_symlink",
    "delete_key_file",
])
def test_dev_key_swapped_before_second_ssh_blocks_psql(fake, monkeypatch, tmp_path, mutation):
    original_read = builder.read_public_key
    read_calls = []
    flip_alt = {"value": False}

    def counting_read(path):
        read_calls.append(Path(path))
        if flip_alt["value"]:
            return ALT_PUBKEY
        return original_read(path)

    monkeypatch.setattr(builder, "read_public_key", counting_read)

    def mutate_before_pg_dump_returns(call):
        assert "pg_dump" in call[3]
        if mutation == "replace_with_alt_key_file":
            fake.key_file.write_text(ALT_PRIVATE_KEY_TEXT, encoding="utf-8")
        elif mutation == "read_public_key_returns_alt":
            flip_alt["value"] = True
        elif mutation == "chmod_world_readable":
            fake.key_file.chmod(0o644)
        elif mutation == "replace_with_symlink":
            target = _write_fixture_key(tmp_path, name="symlink_target_key")
            fake.key_file.unlink()
            fake.key_file.symlink_to(target)
        elif mutation == "delete_key_file":
            fake.key_file.unlink()
        return None

    fake.dev_ssh_hook = mutate_before_pg_dump_returns
    assert builder.main(LIVE) == 1
    assert len(fake.dev_ssh_calls) == 1
    assert "pg_dump" in fake.dev_ssh_calls[0][3]
    assert not _staging_ssh_calls(fake)
    assert not any(fake.inventory.values())
    if mutation in ("replace_with_alt_key_file", "read_public_key_returns_alt"):
        assert len(read_calls) >= 3


@pytest.mark.parametrize("swap_mode", [
    "before_pg_dump_returns",
    "during_vm_describe",
])
def test_dev_key_swapped_during_metadata_check_uses_staged_copy_then_blocks_second_ssh(
    tmp_path, monkeypatch, swap_mode,
):
    _, log_file = _setup_fake_binaries(
        tmp_path,
        monkeypatch,
        dev_vm_seq=[_dev_vm_doc()],
        dev_project_seq=[_dev_project_doc(items=[
            {"key": "ssh-keys", "value": f"{FIXTURE_SSH_USER}:{FIXTURE_PUBKEY_LINE}"}
        ])],
        swap_key_before_pg_dump_returns=(swap_mode == "before_pg_dump_returns"),
        swap_key_during_vm_describe=(swap_mode == "during_vm_describe"),
    )

    assert builder.main(LIVE) == 1

    records = _read_invocations(log_file)
    ssh_calls = [r["argv"] for r in records if r["tool"] == "ssh"]
    keygen_calls = [r["argv"] for r in records if r["tool"] == "ssh-keygen"]
    gcloud_calls = [r["argv"] for r in records if r["tool"] == "gcloud"]
    assert len(ssh_calls) == 1
    assert "pg_dump" in ssh_calls[0][-1]
    assert len(keygen_calls) == 3
    assert not [
        argv for argv in gcloud_calls
        if argv[0] == f"--project={builder.STAGING}" and (
            argv[2:4] == ["compute", "ssh"] or (len(argv) >= 5 and argv[4] == "create")
        )
    ]
