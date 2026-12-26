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
