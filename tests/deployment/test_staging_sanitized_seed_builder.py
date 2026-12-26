"""Isolated fixtures only. Never invoke gcloud or read workstation databases."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from subprocess import run
import sys
import tempfile
import time

import pytest

from scripts.deploy import staging_build_sanitized_seed as builder

CREATED = datetime(2026, 11, 9, tzinfo=timezone.utc)
NAME = "pantheon-stg-sanitized-seed-20261109-v6"
DRY = ["--dry-run", "--snapshot-name", NAME, "--output", "fixture"]
STAGING_IMAGE = "postgres:16@sha256:cf78e76683b9ca8c5733cbbdce6c9262b45b6767934dd0a95e671f9a0fc20685"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected subprocess")

    monkeypatch.setattr(builder.subprocess, "run", unexpected)
    monkeypatch.setattr(builder, "now", lambda: CREATED)
    monkeypatch.delenv("STAGING_POSTGRES_IMAGE", raising=False)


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
    """Record actual gcloud arguments. Simulate inserts that fail after creation."""

    def __init__(self):
        self.vm = {"id": builder.VM_ID, "status": "RUNNING", "name": builder.VM,
                   "selfLink": builder.resource_link(builder.DEV, "instances", builder.VM)}
        self.inventory = {"snapshots": {}, "disks": {}, "instances": {}}
        self.catalog = {builder.EVENTS: {"event_id": "text"}, "other.empty": {"id": "text"}}
        self.rows = [{"event_id": "seed-17"}]
        self.steps = []
        self.deleted = []
        self.fail = None

    def step(self, action):
        self.steps.append(action)
        if action == self.fail:
            raise RuntimeError("simulated failure")

    def __call__(self, project, *args, data=b"", **kwargs):
        assert "fixture-password" not in str(args)
        if project == builder.DEV:
            assert f"--zone={builder.ZONE}" in args
            if args[:3] == ("compute", "instances", "describe"):
                assert args[3] == builder.VM
                return builder.canonical(self.vm)
            assert args[1:3] == ("ssh", builder.VM)
            assert "--tunnel-through-iap" in args and builder.VM_ID in args[-1]
            assert builder.DEV_EXEC in args[-1]
            if "pg_dump" in args[-1]:
                return SCHEMA
            assert b"READ ONLY" in data and b"LIMIT 20" in data
            return builder.canonical(self.catalog) + b"\n" + builder.canonical(self.rows)

        assert project == builder.STAGING
        if args[0] == "secrets":
            self.step("secret")
            return b"fixture-password"
        assert args[0] == "compute"
        if args[1] == "ssh":
            assert "--tunnel-through-iap" in args and args[2] in self.inventory["instances"]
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


@pytest.fixture
def fake(monkeypatch):
    mock = Cloud()
    monkeypatch.setattr(builder, "cloud", mock)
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
    assert fake.steps[-1] == "snapshot"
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
    assert not fake.steps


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

    def transport(project, *args, data=b"", **kwargs):
        if args[:2] == ("compute", "ssh"):
            command = args[-1]
            if project == builder.DEV:
                return client(shlex.split(command)[-1].split(builder.DEV_EXEC)[1], data, "pantheon")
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
