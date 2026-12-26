"""Isolated fixtures only. Never invoke gcloud or read workstation databases."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from scripts.deploy import staging_build_sanitized_seed as builder

CREATED = datetime(2026, 11, 9, tzinfo=timezone.utc)
NAME = "pantheon-stg-sanitized-seed-20261109-v6"
DRY = ["--dry-run", "--snapshot-name", NAME, "--output", "fixture"]


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected subprocess")

    monkeypatch.setattr(builder.subprocess, "run", unexpected)
    monkeypatch.setattr(builder, "now", lambda: CREATED)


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
            self.step("format")
        elif "docker run" in cmd:
            assert data == b"fixture-password" and "/seed/postgres:/var/lib/postgresql/data" in cmd
            assert builder.PG_IMAGE in cmd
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


def test_build_and_cleanup(fake, capsys):
    assert builder.main(LIVE) == 0
    out = capsys.readouterr()
    meta = json.loads(out.out)
    assert not meta["dry_run"] and "fixture-password" not in str(out)
    assert fake.steps[-1] == "snapshot"
    assert not fake.inventory["disks"] and not fake.inventory["instances"]
    snapshot = fake.inventory["snapshots"][NAME]
    assert int(snapshot["labels"]["expires_at_epoch"]) == int(CREATED.timestamp()) + 7 * 86400
    assert len(fake.deleted) == 3 and fake.deleted[1:] == [fake.deleted[0] + "-data", fake.deleted[0] + "-boot"]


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
