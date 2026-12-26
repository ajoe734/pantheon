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
        self.vm = {
            "id": builder.VM_ID, "status": "RUNNING", "name": builder.VM,
            "selfLink": builder.resource_link(builder.DEV, "instances", builder.VM),
            "metadata": {
                "fingerprint": "dev-vm-fp",
                "items": [{"key": "enable-oslogin", "value": "TRUE"}],
            },
        }
        self.dev_project_metadata = {
            "name": builder.DEV,
            "commonInstanceMetadata": {"fingerprint": "dev-proj-fp", "kind": "compute#metadata"},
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
        self.deleted = []
        self.fail = None

    def step(self, action):
        self.steps.append(action)
        if action == self.fail:
            raise RuntimeError("simulated failure")

    def _assert_no_metadata_mutation(self, args):
        forbidden = {"add-metadata", "remove-metadata", "set-metadata"}
        assert not any(arg in forbidden for arg in args), f"metadata mutation forbidden: {args}"

    def _assert_ssh_args(self, project, host, instance_id, args):
        assert "--tunnel-through-iap" in args
        assert "--ssh-key-expire-after=30m" in args
        assert args[1:3] == ("ssh", host)
        command = args[-1]
        assert "project/project-id" in command and project in command
        assert "instance/name" in command and host in command
        assert "instance/id" in command and str(instance_id) in command

    def __call__(self, project, *args, data=b"", **kwargs):
        assert "fixture-password" not in str(args)
        self._assert_no_metadata_mutation(args)
        self.calls.append((project, args))
        if project == builder.DEV:
            if args[:3] == ("compute", "project-info", "describe"):
                assert args == ("compute", "project-info", "describe", "--format=json")
                return builder.canonical(self.dev_project_metadata)
            assert f"--zone={builder.ZONE}" in args
            if args[:3] == ("compute", "instances", "describe"):
                assert args[3] == builder.VM
                return builder.canonical(self.vm)
            self._assert_ssh_args(builder.DEV, builder.VM, builder.VM_ID, args)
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
        if args[1:3] == ("project-info", "describe"):
            assert args == ("compute", "project-info", "describe", "--format=json")
            self.steps.append("project-meta")
            return builder.canonical(self.project_metadata)
        if args[1] == "ssh":
            host = args[2]
            assert host in self.inventory["instances"]
            self._assert_ssh_args(builder.STAGING, host, self.inventory["instances"][host]["id"], args)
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


def _dev_ssh_calls(fake):
    return [
        i for i, (project, args) in enumerate(fake.calls)
        if project == builder.DEV and args[:2] == ("compute", "ssh")
    ]


def _dev_project_meta_calls(fake):
    return [
        i for i, (project, args) in enumerate(fake.calls)
        if project == builder.DEV and args == ("compute", "project-info", "describe", "--format=json")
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


def test_dev_ssh_stays_readonly_with_expiring_key_and_no_metadata_writes(fake):
    args = builder.arguments(LIVE)
    schema = builder.dev_schema()
    assert schema == SCHEMA
    exported_schema, seed = builder.export_dev(args, CREATED)
    assert exported_schema == SCHEMA
    assert seed["metadata"]["source_environment"] == builder.SOURCE
    dev_calls = [c for c in fake.calls if c[0] == builder.DEV]
    assert len(dev_calls) == 6
    ssh_indices = [i for i, (_, call_args) in enumerate(dev_calls) if call_args[:2] == ("compute", "ssh")]
    assert len(ssh_indices) == 3
    describe_args = ("compute", "instances", "describe", builder.VM, f"--zone={builder.ZONE}", "--format=json")
    for idx in ssh_indices:
        assert idx > 0 and dev_calls[idx - 1][1] == describe_args
        call_args = dev_calls[idx][1]
        assert "--tunnel-through-iap" in call_args
        assert "--ssh-key-expire-after=30m" in call_args
        assert builder.DEV_EXEC in call_args[-1]
        assert builder.VM_ID in call_args[-1]
    assert not _dev_project_meta_calls(fake)
    assert not any(c[0] == builder.STAGING for c in fake.calls)


@pytest.mark.parametrize("vm_meta,proj_items,expect_proj_calls", [
    (
        {"fingerprint": "dev-vm-fp", "items": [{"key": "enable-oslogin", "value": "TRUE"}]},
        [],
        0,
    ),
    (
        {"fingerprint": "dev-vm-fp", "items": [{"key": "enable-oslogin", "value": "true"}]},
        [{"key": "enable-oslogin", "value": "FALSE"}],
        0,
    ),
    (
        {"fingerprint": "dev-vm-fp"},
        [{"key": "enable-oslogin", "value": "TRUE"}],
        2,
    ),
    (
        {"fingerprint": "dev-vm-fp", "items": [{"key": "serial-port-enable", "value": "FALSE"}]},
        [{"key": "enable-oslogin", "value": "true"}],
        2,
    ),
])
def test_dev_oslogin_vm_precedence_and_inheritance(fake, vm_meta, proj_items, expect_proj_calls):
    fake.vm["metadata"] = vm_meta
    if proj_items:
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = proj_items
    exported_schema, seed = builder.export_dev(builder.arguments(LIVE), CREATED)
    assert exported_schema == SCHEMA
    assert seed["metadata"]["source_environment"] == builder.SOURCE
    dev_calls = [c for c in fake.calls if c[0] == builder.DEV]
    ssh_indices = [i for i, (_, call_args) in enumerate(dev_calls) if call_args[:2] == ("compute", "ssh")]
    assert len(ssh_indices) == 2
    assert len(_dev_project_meta_calls(fake)) == expect_proj_calls
    describe_args = ("compute", "instances", "describe", builder.VM, f"--zone={builder.ZONE}", "--format=json")
    proj_args = ("compute", "project-info", "describe", "--format=json")
    for idx in ssh_indices:
        if expect_proj_calls:
            assert idx >= 2
            assert dev_calls[idx - 2][1] == describe_args
            assert dev_calls[idx - 1][1] == proj_args
        else:
            assert idx >= 1
            assert dev_calls[idx - 1][1] == describe_args


@pytest.mark.parametrize("case", [
    "vm_false_overrides_project_true",
    "vm_lowercase_false",
    "vm_non_bool_one",
    "vm_empty_value",
    "vm_wrong_key_case",
    "vm_missing_metadata",
    "vm_duplicate_oslogin",
    "both_missing",
    "project_false",
    "project_missing_common",
    "project_wrong_name",
    "project_describe_error",
])
def test_dev_oslogin_blocks_before_first_ssh(fake, monkeypatch, case):
    proj_true = [{"key": "enable-oslogin", "value": "TRUE"}]
    if case == "vm_false_overrides_project_true":
        fake.vm["metadata"]["items"] = [{"key": "enable-oslogin", "value": "FALSE"}]
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = proj_true
    elif case == "vm_lowercase_false":
        fake.vm["metadata"]["items"] = [{"key": "enable-oslogin", "value": "false"}]
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = proj_true
    elif case == "vm_non_bool_one":
        fake.vm["metadata"]["items"] = [{"key": "enable-oslogin", "value": "1"}]
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = proj_true
    elif case == "vm_empty_value":
        fake.vm["metadata"]["items"] = [{"key": "enable-oslogin", "value": ""}]
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = proj_true
    elif case == "vm_wrong_key_case":
        fake.vm["metadata"]["items"] = [{"key": "ENABLE-OSLOGIN", "value": "TRUE"}]
    elif case == "vm_missing_metadata":
        fake.vm.pop("metadata", None)
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = proj_true
    elif case == "vm_duplicate_oslogin":
        fake.vm["metadata"]["items"] = [
            {"key": "enable-oslogin", "value": "FALSE"},
            {"key": "enable-oslogin", "value": "TRUE"},
        ]
    elif case == "both_missing":
        fake.vm["metadata"]["items"] = []
    elif case == "project_false":
        fake.vm["metadata"]["items"] = []
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = [
            {"key": "enable-oslogin", "value": "FALSE"}
        ]
    elif case == "project_missing_common":
        fake.vm["metadata"]["items"] = []
        fake.dev_project_metadata.pop("commonInstanceMetadata", None)
    elif case == "project_wrong_name":
        fake.vm["metadata"]["items"] = []
        fake.dev_project_metadata["name"] = builder.STAGING
        fake.dev_project_metadata["commonInstanceMetadata"]["items"] = proj_true
    elif case == "project_describe_error":
        fake.vm["metadata"]["items"] = []

        def transport(project, *args, data=b"", **kwargs):
            if project == builder.DEV and args[:3] == ("compute", "project-info", "describe"):
                raise subprocess.CalledProcessError(1, ["gcloud"])
            return fake(project, *args, data=data, **kwargs)

        monkeypatch.setattr(builder, "cloud", transport)

    assert builder.main(LIVE) == 1
    assert not _dev_ssh_calls(fake)
    assert not _staging_ssh_calls(fake)
    assert not any(fake.inventory.values())
    assert len(_staging_meta_calls(fake)) >= 2
    if case in (
        "vm_false_overrides_project_true",
        "vm_lowercase_false",
        "vm_non_bool_one",
        "vm_empty_value",
        "vm_missing_metadata",
        "vm_duplicate_oslogin",
    ):
        assert not _dev_project_meta_calls(fake)


@pytest.mark.parametrize("case", [
    "vm_flipped_false",
    "vm_removed_project_missing",
    "inherited_project_flipped_false",
    "inherited_project_removed",
    "inherited_vm_override_false",
    "inherited_project_error",
    "vm_status_changed",
])
def test_dev_oslogin_change_before_second_ssh_blocks_second_ssh(fake, monkeypatch, case):
    vm_calls = 0
    proj_calls = 0
    proj_true = {"name": builder.DEV, "commonInstanceMetadata": {
        "fingerprint": "dev-proj-fp", "items": [{"key": "enable-oslogin", "value": "TRUE"}]}}
    proj_false = {"name": builder.DEV, "commonInstanceMetadata": {
        "fingerprint": "dev-proj-fp-2", "items": [{"key": "enable-oslogin", "value": "FALSE"}]}}
    proj_empty = {"name": builder.DEV, "commonInstanceMetadata": {
        "fingerprint": "dev-proj-fp-2"}}

    def transport(project, *args, data=b"", **kwargs):
        nonlocal vm_calls, proj_calls
        if project == builder.DEV and args[:3] == ("compute", "instances", "describe"):
            vm_calls += 1
            vm = json.loads(fake(project, *args, data=data, **kwargs))
            if case == "vm_flipped_false":
                val = "TRUE" if vm_calls == 1 else "FALSE"
                vm["metadata"] = {"fingerprint": "dev-vm-fp", "items": [{"key": "enable-oslogin", "value": val}]}
            elif case == "vm_removed_project_missing":
                items = [{"key": "enable-oslogin", "value": "TRUE"}] if vm_calls == 1 else []
                vm["metadata"] = {"fingerprint": "dev-vm-fp", "items": items}
            elif case in ("inherited_project_flipped_false", "inherited_project_removed", "inherited_project_error"):
                vm["metadata"] = {"fingerprint": "dev-vm-fp", "items": []}
            elif case == "inherited_vm_override_false":
                items = [] if vm_calls == 1 else [{"key": "enable-oslogin", "value": "FALSE"}]
                vm["metadata"] = {"fingerprint": "dev-vm-fp", "items": items}
            elif case == "vm_status_changed":
                vm["status"] = "RUNNING" if vm_calls == 1 else "STOPPING"
            return builder.canonical(vm)
        if project == builder.DEV and args[:3] == ("compute", "project-info", "describe"):
            proj_calls += 1
            fake.calls.append((project, args))
            if case == "vm_flipped_false":
                return builder.canonical(proj_true)
            if case == "vm_removed_project_missing":
                return builder.canonical(proj_empty)
            if case == "inherited_project_flipped_false":
                return builder.canonical(proj_true if proj_calls == 1 else proj_false)
            if case == "inherited_project_removed":
                return builder.canonical(proj_true if proj_calls == 1 else proj_empty)
            if case == "inherited_vm_override_false":
                return builder.canonical(proj_true)
            if case == "inherited_project_error":
                if proj_calls == 1:
                    return builder.canonical(proj_true)
                raise subprocess.CalledProcessError(1, ["gcloud"])
        return fake(project, *args, data=data, **kwargs)

    monkeypatch.setattr(builder, "cloud", transport)
    assert builder.main(LIVE) == 1
    dev_ssh_indices = _dev_ssh_calls(fake)
    assert len(dev_ssh_indices) == 1
    assert "pg_dump" in fake.calls[dev_ssh_indices[0]][1][-1]
    assert not _staging_ssh_calls(fake)
    assert not any(fake.inventory.values())
    assert len(_staging_meta_calls(fake)) >= 2


def _dev_vm_doc(*, items=None, include_metadata=True, status="RUNNING"):
    doc = {
        "id": builder.VM_ID,
        "status": status,
        "name": builder.VM,
        "selfLink": builder.resource_link(builder.DEV, "instances", builder.VM),
    }
    if include_metadata:
        meta = {"fingerprint": "dev-vm-fp-e2e"}
        if items is not None:
            meta["items"] = items
        doc["metadata"] = meta
    return doc


def _dev_project_doc(*, items=None):
    common = {"fingerprint": "dev-proj-fp-e2e", "kind": "compute#metadata"}
    if items is not None:
        common["items"] = items
    return {"name": builder.DEV, "commonInstanceMetadata": common}


def _setup_fake_gcloud(tmp_path, monkeypatch, *, dev_vm_seq, dev_project_seq):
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
    }))
    fake_gcloud = tmp_path / "gcloud"
    fake_gcloud.write_text(f"""#!{sys.executable}
import json
from pathlib import Path
import sys

DEV = {builder.DEV!r}
VM = {builder.VM!r}
VM_ID = {builder.VM_ID!r}
STAGING = {builder.STAGING!r}
ZONE = {builder.ZONE!r}
EVENTS = {builder.EVENTS!r}
METADATA = {builder.METADATA!r}
SCHEMA = {SCHEMA.decode()!r}
CATALOG = {{EVENTS: {{"event_id": "text"}}, "other.empty": {{"id": "text"}}}}
ROWS = [{{"event_id": "seed-17"}}]

state_path = Path({str(state_file)!r})
log_path = Path({str(log_file)!r})
argv = sys.argv[1:]
stdin_data = sys.stdin.buffer.read()

with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": argv, "stdin_len": len(stdin_data)}}) + "\\n")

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
        if "error" in entry:
            sys.exit(entry["error"])
        sys.stdout.buffer.write(canonical(entry))
    elif args[:3] == ["compute", "project-info", "describe"]:
        entry = next_entry("dev_project_seq", "dev_project_idx")
        if "error" in entry:
            sys.exit(entry["error"])
        sys.stdout.buffer.write(canonical(entry))
    elif args[:2] == ["compute", "ssh"]:
        cmd = args[-1]
        if "pg_dump" in cmd:
            sys.stdout.buffer.write(SCHEMA.encode())
        else:
            sys.stdout.buffer.write(canonical(CATALOG) + b"\\n" + canonical(ROWS))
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
    monkeypatch.setattr(builder.subprocess, "run", run)
    monkeypatch.setenv("PATH", str(tmp_path))
    return state_file, log_file


@pytest.mark.parametrize("dev_oslogin_mode", ["vm_explicit", "project_inherited"])
def test_end_to_end_with_fake_gcloud_binary(tmp_path, monkeypatch, dev_oslogin_mode):
    if dev_oslogin_mode == "vm_explicit":
        dev_vm_seq = [_dev_vm_doc(items=[{"key": "enable-oslogin", "value": "TRUE"}])]
        dev_project_seq = [_dev_project_doc()]
    else:
        dev_vm_seq = [_dev_vm_doc(items=[])]
        dev_project_seq = [_dev_project_doc(items=[{"key": "enable-oslogin", "value": "TRUE"}])]
    state_file, log_file = _setup_fake_gcloud(
        tmp_path, monkeypatch, dev_vm_seq=dev_vm_seq, dev_project_seq=dev_project_seq,
    )

    assert builder.main(LIVE) == 0

    invocations = [json.loads(line)["argv"] for line in log_file.read_text().splitlines()]
    assert invocations
    forbidden = {"add-metadata", "remove-metadata", "set-metadata"}
    for argv in invocations:
        assert argv[0] in (f"--project={builder.DEV}", f"--project={builder.STAGING}")
        assert argv[1] == "--quiet"
        assert "fixture-password" not in str(argv)
        assert not any(arg in forbidden for arg in argv)

    vm_creates = [
        i for i, argv in enumerate(invocations)
        if argv[0] == f"--project={builder.STAGING}" and argv[2:5] == ["compute", "instances", "create"]
    ]
    assert len(vm_creates) == 1
    vm_args = invocations[vm_creates[0]]
    assert "--metadata=enable-oslogin=TRUE,block-project-ssh-keys=TRUE" in vm_args
    assert "--no-service-account" in vm_args
    assert "--no-scopes" in vm_args
    assert "--tags=pantheon-iap" in vm_args

    ssh_calls = [argv for argv in invocations if argv[2:4] == ["compute", "ssh"]]
    assert len(ssh_calls) >= 3
    for argv in ssh_calls:
        assert "--tunnel-through-iap" in argv
        assert "--ssh-key-expire-after=30m" in argv

    dev_calls = [argv for argv in invocations if argv[0] == f"--project={builder.DEV}"]
    assert dev_calls
    for argv in dev_calls:
        assert argv[2:5] == ["compute", "instances", "describe"] or (
            argv[2:5] == ["compute", "project-info", "describe"]
        ) or (
            argv[2:4] == ["compute", "ssh"] and builder.DEV_EXEC in argv[-1]
        )
    dev_describe_indices = [
        i for i, argv in enumerate(dev_calls) if argv[2:5] == ["compute", "instances", "describe"]
    ]
    dev_proj_indices = [
        i for i, argv in enumerate(dev_calls) if argv[2:5] == ["compute", "project-info", "describe"]
    ]
    dev_ssh_indices = [
        i for i, argv in enumerate(dev_calls) if argv[2:4] == ["compute", "ssh"]
    ]
    assert len(dev_describe_indices) == 2
    assert len(dev_ssh_indices) == 2
    if dev_oslogin_mode == "vm_explicit":
        assert dev_proj_indices == []
        for idx in dev_ssh_indices:
            assert idx > 0 and dev_calls[idx - 1][2:5] == ["compute", "instances", "describe"]
    else:
        assert len(dev_proj_indices) == 2
        for idx in dev_ssh_indices:
            assert idx >= 2
            assert dev_calls[idx - 2][2:5] == ["compute", "instances", "describe"]
            assert dev_calls[idx - 1][2:5] == ["compute", "project-info", "describe"]

    meta_calls = [
        i for i, argv in enumerate(invocations)
        if argv == [f"--project={builder.STAGING}", "--quiet", "compute", "project-info", "describe", "--format=json"]
    ]
    assert len(meta_calls) == 2
    first_staging_write = min(
        i for i, argv in enumerate(invocations)
        if argv[0] == f"--project={builder.STAGING}" and argv[2:5] in (
            ["compute", "disks", "create"],
            ["compute", "instances", "create"],
            ["compute", "snapshots", "create"],
        )
    )
    last_staging_delete = max(
        i for i, argv in enumerate(invocations)
        if argv[0] == f"--project={builder.STAGING}" and len(argv) >= 5 and argv[4] == "delete"
    )
    assert meta_calls[0] < first_staging_write
    assert meta_calls[1] > last_staging_delete

    final_state = json.loads(state_file.read_text())
    assert not final_state["inventory"]["disks"]
    assert not final_state["inventory"]["instances"]
    assert list(final_state["inventory"]["snapshots"]) == [NAME]


@pytest.mark.parametrize("case,dev_vm_seq,dev_project_seq,expected_dev_ssh,expected_dev_proj", [
    (
        "vm_false_override",
        [_dev_vm_doc(items=[{"key": "enable-oslogin", "value": "FALSE"}])],
        [_dev_project_doc(items=[{"key": "enable-oslogin", "value": "TRUE"}])],
        0,
        0,
    ),
    (
        "missing_both",
        [_dev_vm_doc(items=[])],
        [_dev_project_doc()],
        0,
        1,
    ),
    (
        "missing_vm_metadata",
        [_dev_vm_doc(include_metadata=False)],
        [_dev_project_doc(items=[{"key": "enable-oslogin", "value": "TRUE"}])],
        0,
        0,
    ),
    (
        "project_describe_fails",
        [_dev_vm_doc(items=[])],
        [{"error": 1}],
        0,
        1,
    ),
    (
        "second_ssh_vm_flipped_false",
        [
            _dev_vm_doc(items=[{"key": "enable-oslogin", "value": "TRUE"}]),
            _dev_vm_doc(items=[{"key": "enable-oslogin", "value": "FALSE"}]),
        ],
        [_dev_project_doc(items=[{"key": "enable-oslogin", "value": "TRUE"}])],
        1,
        0,
    ),
    (
        "second_ssh_project_flipped_false",
        [_dev_vm_doc(items=[])],
        [
            _dev_project_doc(items=[{"key": "enable-oslogin", "value": "TRUE"}]),
            _dev_project_doc(items=[{"key": "enable-oslogin", "value": "FALSE"}]),
        ],
        1,
        2,
    ),
    (
        "second_ssh_inherited_vm_override_false",
        [
            _dev_vm_doc(items=[]),
            _dev_vm_doc(items=[{"key": "enable-oslogin", "value": "FALSE"}]),
        ],
        [_dev_project_doc(items=[{"key": "enable-oslogin", "value": "TRUE"}])],
        1,
        1,
    ),
])
def test_fake_gcloud_binary_blocks_dev_ssh_when_oslogin_not_proven(
    tmp_path, monkeypatch, case, dev_vm_seq, dev_project_seq, expected_dev_ssh, expected_dev_proj,
):
    _, log_file = _setup_fake_gcloud(
        tmp_path, monkeypatch, dev_vm_seq=dev_vm_seq, dev_project_seq=dev_project_seq,
    )
    assert builder.main(LIVE) == 1
    invocations = [json.loads(line)["argv"] for line in log_file.read_text().splitlines()]
    forbidden = {"add-metadata", "remove-metadata", "set-metadata"}
    assert not any(arg in forbidden for argv in invocations for arg in argv)

    dev_ssh_calls = [
        argv for argv in invocations
        if argv[0] == f"--project={builder.DEV}" and argv[2:4] == ["compute", "ssh"]
    ]
    assert len(dev_ssh_calls) == expected_dev_ssh
    if expected_dev_ssh == 1:
        assert "pg_dump" in dev_ssh_calls[0][-1]

    dev_proj_calls = [
        argv for argv in invocations
        if argv[0] == f"--project={builder.DEV}" and argv[2:5] == ["compute", "project-info", "describe"]
    ]
    assert len(dev_proj_calls) == expected_dev_proj

    staging_writes_or_ssh = [
        argv for argv in invocations
        if argv[0] == f"--project={builder.STAGING}" and (
            argv[2:4] == ["compute", "ssh"]
            or (len(argv) >= 5 and argv[4] == "create")
        )
    ]
    assert not staging_writes_or_ssh
