#!/usr/bin/env python3
"""Build a bounded Dev Postgres seed for ephemeral staging, or rehearse offline."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import subprocess
import sys
import time

if __package__:
    from . import staging_sanitize as sanitizer
else:
    import staging_sanitize as sanitizer


DEV = "pantheon-dev-20260902"
VM = "pantheon-dev-deploy"
VM_ID = "7359126697477292303"
STAGING = "pantheon-stg-20260902"
ZONE = "asia-east1-b"
SOURCE = "dev_sanitized_seed"
PG_IMAGE = "postgres:16-alpine@sha256:6b202572e5a92a4938fa080be515ad270515fc2d4a5850fa4ca10b0bd3efad89"
EVENTS = "public.telemetry_events"
METADATA = "sanitized/snapshot-metadata.json"
PREFIX = "pantheon-stg-sanitized-seed-"
Error = sanitizer.SanitizationError


def require(ok, reason):
    if not ok:
        raise Error(reason)


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def check_name(name, created):
    require(re.fullmatch(PREFIX + created.strftime("%Y%m%d") + r"-v[1-9][0-9]{0,8}", name),
            "invalid seed name or UTC date")


def verify(dataset, name, schema, at):
    meta = sanitizer.validate_sanitized_snapshot_metadata(dataset["metadata"])
    require(meta["snapshot_name"] == name and meta["source_environment"] == SOURCE,
            "unexpected source or snapshot")
    created = datetime.strptime(meta.get("created_at", ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    check_name(name, created)
    require(created <= at < created + timedelta(days=meta["retention_days"]), "future or expired seed")
    require(schema and meta["schema_migration_sha256"] == digest(schema), "schema mismatch")
    require(meta.get("dataset_sha256") == digest(canonical(dataset["tables"])), "dataset mismatch")
    require(EVENTS in dataset["catalog"], "missing telemetry catalog")
    sanitizer.verify_sanitized_dataset(dataset)


def prepare(name, days, created, schema, catalog, tables, *, dry_run):
    check_name(name, created)
    metadata = {
        "snapshot_name": name, "source_environment": SOURCE,
        "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"), "retention_days": days,
        "schema_migration_sha256": digest(schema), "dry_run": dry_run,
    }
    seed = sanitizer.sanitize_dataset({"metadata": metadata, "catalog": catalog, "tables": tables})
    verify(seed, name, schema, created)
    return seed


def offline(name, days, created, output):
    schema = b"CREATE TABLE public.telemetry_events (event_id text, payload jsonb, lease_token text);"
    catalog = {EVENTS: {"event_id": "text", "payload": "jsonb", "lease_token": "text"}}
    tables = {EVENTS: [{"event_id": "sample", "lease_token": "fixture-only",
                        "payload": {"email": "sample@example.org", "phone": "123", "api_key": "discard"}}]}
    seed = prepare(name, days, created, schema, catalog, tables, dry_run=True)
    output.mkdir(mode=0o700)
    (output / "sanitized").mkdir(mode=0o700)
    for path, raw in ((METADATA, canonical(seed["metadata"])), ("schema.sql", schema),
                      ("dataset.json", canonical(seed))):
        (output / path).write_bytes(raw)
    readback = json.loads((output / "dataset.json").read_bytes())
    require(readback["metadata"] == json.loads((output / METADATA).read_bytes()), "metadata mismatch")
    verify(readback, name, (output / "schema.sql").read_bytes(), created)
    return seed["metadata"]


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--live", action="store_true")
    parser.add_argument("--snapshot-name", required=True)
    parser.add_argument("--retention-days", type=int, choices=range(1, 8), default=7)
    parser.add_argument("--output", type=Path, help="new directory for offline fixtures only")
    parser.add_argument("--schema-sha256", help="reviewed normalized Dev schema-only dump digest")
    parser.add_argument("--password-secret", help="staging Postgres Secret Manager name")
    parser.add_argument("--source-environment", choices=[SOURCE], default=SOURCE)
    parser.add_argument("--source-project", choices=[DEV], default=DEV)
    parser.add_argument("--source-host", choices=[VM], default=VM)
    parser.add_argument("--project", choices=[STAGING], default=STAGING)
    parser.add_argument("--zone", choices=[ZONE], default=ZONE)
    args = parser.parse_args(argv)
    if args.dry_run:
        require(args.output and args.schema_sha256 is None and args.password_secret is None,
                "dry-run requires only --output")
    else:
        require(args.output is None and sanitizer.SHA256_PREFIXED_RE.fullmatch(args.schema_sha256 or ""),
                "live requires a pinned schema and no fixture")
        require(re.fullmatch(r"pantheon-(?:staging|stg)-postgres-password", args.password_secret or ""),
                "expected isolated staging password secret")
    return args
