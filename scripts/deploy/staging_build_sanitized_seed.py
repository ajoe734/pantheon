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
# Physical PGDATA must use the same libc and collation as the staging restore.
PG_IMAGE = "postgres:16@sha256:cf78e76683b9ca8c5733cbbdce6c9262b45b6767934dd0a95e671f9a0fc20685"
EVENTS = "public.telemetry_events"
METADATA = "sanitized/snapshot-metadata.json"
PREFIX = "pantheon-stg-sanitized-seed-"
BUILDER_VM_METADATA = {
    "enable-oslogin": "TRUE",
    "block-project-ssh-keys": "TRUE",
}
SSH_KEY_EXPIRE_AFTER = "30m"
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
    stamp = meta.get("created_at")
    require(isinstance(stamp, str), "missing creation time")
    created = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    require(stamp == created.strftime("%Y-%m-%dT%H:%M:%SZ"), "noncanonical creation time")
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
    parser.add_argument("--postgres-image", choices=[PG_IMAGE],
                        help="assert the live staging image pin without overriding STAGING_POSTGRES_IMAGE")
    parser.add_argument("--source-environment", choices=[SOURCE], default=SOURCE)
    parser.add_argument("--source-project", choices=[DEV], default=DEV)
    parser.add_argument("--source-host", choices=[VM], default=VM)
    parser.add_argument("--project", choices=[STAGING], default=STAGING)
    parser.add_argument("--zone", choices=[ZONE], default=ZONE)
    args = parser.parse_args(argv)
    if args.dry_run:
        require(args.output and args.schema_sha256 is None and args.password_secret is None
                and args.postgres_image is None,
                "dry-run requires only --output")
    else:
        require(args.output is None and sanitizer.SHA256_PREFIXED_RE.fullmatch(args.schema_sha256 or ""),
                "live requires a pinned schema and no fixture")
        require(re.fullmatch(r"pantheon-(?:staging|stg)-postgres-password", args.password_secret or ""),
                "expected isolated staging password secret")
    return args


def check_environment():
    for key, expected in (("DEV_GCP_DEPLOY_PROJECT_ID", DEV), ("DEV_VM", VM), ("DEV_ZONE", ZONE),
                          ("DEV_DEPLOY_SSH_HOST", "35.194.154.62"),
                          ("STAGING_GCP_PROJECT_ID", STAGING), ("STAGING_GCP_ZONE", ZONE),
                          ("STAGING_POSTGRES_USER", "pantheon_stg"), ("STAGING_POSTGRES_DB", "pantheon_staging"),
                          ("STAGING_POSTGRES_IMAGE", PG_IMAGE)):
        require(os.environ.get(key, expected) == expected, "conflicting deployment identity")


# Same catalog shape as the pre-owner-start collector. Keep even empty relations.
CATALOG_SQL = """
SELECT json_object_agg(rel, cols) FROM (
  SELECT table_schema || '.' || table_name AS rel,
         json_object_agg(column_name, json_build_object(
           'type', data_type, 'nullable', is_nullable = 'YES',
           'has_default', column_default IS NOT NULL)) AS cols
  FROM information_schema.columns
  WHERE table_schema NOT IN ('pg_catalog','information_schema')
    AND table_schema NOT LIKE 'pg_toast%' AND table_schema NOT LIKE 'pg_temp%'
  GROUP BY table_schema, table_name
) c;
"""
# Copy only timing and cursor data. Don't export arbitrary payloads, sessions,
# original identifiers, or any operational state from the application tables.
SAMPLE_SQL = """
SELECT json_agg(row_to_json(t)) FROM (
  SELECT 'seed-' || ingested_seq AS event_id, 'staging_seed' AS event_type,
         created_at, '{}'::jsonb AS payload, ingested_seq, ingested_at
  FROM public.telemetry_events ORDER BY ingested_seq DESC LIMIT 20
) t;
"""
DUMP = ("pg_dump --schema-only --no-owner --no-privileges --no-comments "
        "--no-security-labels --no-publications --no-subscriptions")
PSQL = "psql -X -qAt -v ON_ERROR_STOP=1"
DEV_EXEC = ("sudo -n docker exec -i pantheon-postgres-1 env -i "
            "PATH=/usr/local/bin:/usr/bin:/bin PGHOST=/var/run/postgresql PGPORT=5432 "
            "PGUSER=postgres PGDATABASE=pantheon PGOPTIONS=-cdefault_transaction_read_only=on ")
STG_EXEC = "docker exec -i seed-db env PGUSER=pantheon_stg PGDATABASE=pantheon_staging "


def cloud(project, *args, data=b"", timeout=300):
    # Neither query output, credentials nor remote diagnostics go into log messages.
    require(project in (DEV, STAGING), "unknown cloud project")
    return subprocess.run(
        ["gcloud", f"--project={project}", "--quiet", *args],
        input=data, capture_output=True, check=True, timeout=timeout,
    ).stdout


def resource_link(project, kind, name):
    location = "global" if kind == "snapshots" else f"zones/{ZONE}"
    return f"https://www.googleapis.com/compute/v1/projects/{project}/{location}/{kind}/{name}"


def ssh(project, host, instance_id, command, data=b""):
    require(str(instance_id).isdecimal(), "missing instance ID")
    require((project, host, instance_id) == (DEV, VM, VM_ID)
            or (project == STAGING and re.fullmatch("stg-seed-[0-9a-f]{24}", host)),
            "unexpected SSH target")
    # Check the GCE identity inside the session too, before using the local
    # Unix socket or formatting a device. No caller-provided DSN or SSH target.
    guard = f"""
set -euo pipefail
meta() {{ curl --noproxy '*' -fsS --max-time 5 -H 'Metadata-Flavor: Google' "http://169.254.169.254/computeMetadata/v1/$1"; }}
test "$(meta project/project-id)" = {project}
test "$(meta instance/name)" = {host}
test "$(meta instance/id)" = {instance_id}
"""
    return cloud(project, "compute", "ssh", host, f"--zone={ZONE}", "--tunnel-through-iap",
                 f"--ssh-key-expire-after={SSH_KEY_EXPIRE_AFTER}",
                 "--command=bash -c " + shlex.quote(guard + command), data=data, timeout=600)


def normalized_schema(raw):
    # Recent pg_dump versions randomize the psql restrict key on each dump.
    schema = re.sub(rb"(?m)^\\(?:un)?restrict [A-Za-z0-9]+$", b"", raw)
    require(0 < len(schema) <= 4 * 1024 * 1024 and b"CREATE TABLE public.telemetry_events" in schema,
            "missing or oversized schema")
    require(not re.search(rb"(?m)^\s*\\", schema), "unexpected psql command")
    text = schema.decode()
    require(not re.search(r"(?i)\b(?:password|dblink|foreign\s+(?:table|server)|user\s+mapping)\b", text)
            and not sanitizer.RAW_EMAIL_RE.search(text)
            and not any(pattern.search(text) for pattern in sanitizer.SECRET_VALUE_PATTERNS),
            "unsafe schema")
    return schema


def dev_project_metadata():
    info = json.loads(cloud(DEV, "compute", "project-info", "describe", "--format=json"))
    require(isinstance(info, dict) and info.get("name") == DEV,
            "unexpected Dev project info")
    meta = info.get("commonInstanceMetadata")
    require(isinstance(meta, dict), "missing Dev project metadata")
    return metadata_map(meta, "invalid Dev project metadata")


def verify_dev_ssh_target():
    vm = json.loads(cloud(DEV, "compute", "instances", "describe", VM, f"--zone={ZONE}", "--format=json"))
    require(isinstance(vm, dict)
            and vm.get("selfLink") == resource_link(DEV, "instances", VM)
            and vm.get("id") == VM_ID
            and vm.get("name") == VM
            and vm.get("status") == "RUNNING",
            "unexpected Dev instance")
    meta = vm.get("metadata")
    require(isinstance(meta, dict), "missing Dev VM metadata")
    vm_items = metadata_map(meta, "invalid Dev VM metadata")
    if "enable-oslogin" in vm_items:
        require(vm_items["enable-oslogin"].lower() == "true",
                "Dev VM OS Login is disabled")
        return
    project_items = dev_project_metadata()
    require(project_items.get("enable-oslogin", "").lower() == "true",
            "Dev effective OS Login is not enabled")


def dev_ssh(command, data=b""):
    verify_dev_ssh_target()
    return ssh(DEV, VM, VM_ID, command, data)


def dev_schema():
    """Read the same schema-only material for prior review and for the build."""
    check_environment()
    return normalized_schema(dev_ssh(DEV_EXEC + DUMP))


def export_dev(args, created):
    schema = dev_schema()
    require(digest(schema) == args.schema_sha256, "unreviewed Dev schema")
    sql = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL TIME ZONE 'UTC';\n"
    raw = dev_ssh(DEV_EXEC + PSQL, (sql + CATALOG_SQL + SAMPLE_SQL + "COMMIT;").encode())
    catalog, rows = map(json.loads, raw.splitlines())
    require(isinstance(rows, list) and 0 < len(rows) <= 20 and len(canonical(rows)) <= 32768,
            "missing or oversized Dev sample")
    tables = {rel: [] for rel in catalog}
    tables[EVENTS] = rows
    seed = prepare(args.snapshot_name, args.retention_days, created, schema, catalog, tables, dry_run=False)
    return schema, seed


def resources(kind):
    zone = [] if kind == "snapshots" else [f"--zones={ZONE}"]
    rows = json.loads(cloud(STAGING, "compute", kind, "list", *zone, "--format=json"))
    require(isinstance(rows, list), "invalid staging inventory")
    return {row["name"]: row for row in rows}


def metadata_map(meta, reason):
    require(isinstance(meta, dict), reason)
    raw_items = meta.get("items", [])
    require(isinstance(raw_items, list), reason)
    parsed = {}
    for entry in raw_items:
        require(isinstance(entry, dict) and isinstance(entry.get("key"), str)
                and isinstance(entry.get("value"), str), reason)
        key = entry["key"]
        require(key not in parsed, reason)
        parsed[key] = entry["value"]
    return parsed


def verify_builder_vm_metadata(vm):
    meta = vm.get("metadata")
    require(isinstance(meta, dict) and isinstance(meta.get("items"), list),
            "missing builder VM metadata")
    items = metadata_map(meta, "invalid builder VM metadata")
    for key, expected in BUILDER_VM_METADATA.items():
        require(items.get(key) == expected, "unexpected builder VM metadata")
    require(not any(k.lower() in ("ssh-keys", "sshkeys") for k in items),
            "unexpected builder VM SSH key metadata")


def staging_project_metadata():
    info = json.loads(cloud(STAGING, "compute", "project-info", "describe", "--format=json"))
    require(isinstance(info, dict) and info.get("name") == STAGING,
            "unexpected staging project info")
    meta = info.get("commonInstanceMetadata")
    require(isinstance(meta, dict), "missing staging project metadata")
    fingerprint = meta.get("fingerprint")
    require(isinstance(fingerprint, str) and bool(fingerprint),
            "missing staging project metadata fingerprint")
    items = metadata_map(meta, "invalid staging project metadata")
    return {"fingerprint": fingerprint, "items": items}


def check_staging_project_metadata_unchanged(before):
    require(staging_project_metadata() == before, "staging project metadata changed")


def check_inventory(name):
    snapshots = resources("snapshots")
    require(name not in snapshots and sum(n.startswith(PREFIX) for n in snapshots) < 2,
            "snapshot collision or inventory cap")


class Build:
    def __init__(self, created):
        self.token = secrets.token_hex(12)
        self.host = "stg-seed-" + self.token
        self.created = created

    def owned(self, kind, name, row):
        return (row.get("name") == name
                and row.get("labels", {}).get("seed_build") == self.token
                and row.get("selfLink") == resource_link(STAGING, kind, name)
                and str(row.get("id")).isdecimal())

    def cleanup(self, kind, name, identity):
        # A transport failure can follow a successful insert. Reconcile using
        # our random create-time label, plus numeric id once known. A conflict
        # or a replacement with the same name never authorizes deletion.
        for attempt in range(3):
            try:
                row = resources(kind).get(name)
                if not row:
                    return
                if not self.owned(kind, name, row) or row["id"] != identity.get("id", row["id"]):
                    print(f"Skipped unowned {kind}/{name}", file=sys.stderr)
                    return
                zone = [] if kind == "snapshots" else [f"--zone={ZONE}"]
                cloud(STAGING, "compute", kind, "delete", name, *zone)
                require(name not in resources(kind), "delete readback failed")
                return
            except (OSError, ValueError, subprocess.SubprocessError):
                if attempt == 2:
                    raise Error(f"cleanup failed for {kind}/{name}") from None
                time.sleep(2)

    def create(self, stack, kind, name, *flags, ttl=7200):
        require(name not in resources(kind), "existing resource")
        identity = {}
        stack.callback(self.cleanup, kind, name, identity)
        expires = self.created + timedelta(seconds=ttl)
        labels = (f"environment=staging,owner=seed-builder,seed_build={self.token},"
                  f"created_at_epoch={int(self.created.timestamp())},expires_at_epoch={int(expires.timestamp())}")
        if kind != "snapshots":
            labels += (f",cleanup_policy=automatic,release_id={self.host},workflow_run_id={self.token},"
                       f"created_at={self.created:%Y%m%dt%H%M%Sz},expires_at={expires:%Y%m%dt%H%M%Sz}")
        zone = [] if kind == "snapshots" else [f"--zone={ZONE}"]
        cloud(STAGING, "compute", kind, "create", name, *zone, f"--labels={labels}", *flags)
        row = resources(kind)[name]
        require(self.owned(kind, name, row), "unverified resource")
        identity["id"] = row["id"]
        return row

    def provision(self, stack, name):
        # Atomic creation of this zonal boot disk serializes builders. Recheck
        # the snapshot bound while holding it. Release it last.
        boot, data = "stg-seed-builder-boot", self.host + "-data"
        self.create(stack, "disks", boot, "--size=20GB", "--type=pd-balanced",
                    "--image-project=debian-cloud", "--image-family=debian-12")
        check_inventory(name)
        disk = self.create(stack, "disks", data, "--size=100GB", "--type=pd-balanced")
        metadata_flag = "--metadata=" + ",".join(f"{k}={v}" for k, v in BUILDER_VM_METADATA.items())
        vm = self.create(stack, "instances", self.host, "--machine-type=e2-standard-2",
                         "--network=pantheon-staging", "--subnet=pantheon-staging-asia-east1",
                         "--tags=pantheon-iap", "--no-service-account", "--no-scopes",
                         metadata_flag,
                         f"--disk=name={boot},boot=yes,auto-delete=no",
                         f"--disk=name={data},device-name=staging-data,auto-delete=no")
        require(vm.get("name") == self.host
                and vm.get("selfLink") == resource_link(STAGING, "instances", self.host)
                and not vm.get("serviceAccounts") and len(vm["disks"]) == 2 and any(
                    d["deviceName"] == "staging-data" and not d["boot"] and d["source"] == disk["selfLink"]
                    for d in vm["disks"]), "unexpected builder attachments")
        verify_builder_vm_metadata(vm)
        self.vm_id = vm["id"]
        for attempt in range(24):
            try:
                self.remote("true")
                return disk
            except subprocess.CalledProcessError:
                if attempt == 23:
                    raise
                time.sleep(5)

    def remote(self, script, data=b""):
        return ssh(STAGING, self.host, self.vm_id,
                   "sudo -n bash -euo pipefail -c " + shlex.quote(script), data)

    def populate(self, secret, schema, seed):
        self.remote(f"""
device=/dev/disk/by-id/google-staging-data
test -b "$device"
signatures=$(wipefs --noheadings --output TYPE "$device")
test -z "$signatures"
mkfs.ext4 -q "$device"
mkdir /seed
mount "$device" /seed
mountpoint -q /seed
install -d -m 700 /seed/sanitized
export DEBIAN_FRONTEND=noninteractive
apt-get -q update
apt-get -qy install docker.io
docker pull {PG_IMAGE}
""")
        password = cloud(STAGING, "secrets", "versions", "access", "latest", f"--secret={secret}").rstrip(b"\r\n")
        require(password and b"\n" not in password and b"\r" not in password, "invalid staging password")
        self.remote(f"""
umask 077
trap 'rm -f /run/seed-password' EXIT
cat > /run/seed-password
docker run --name seed-db --network none -d \
  -v /run/seed-password:/run/password:ro -v /seed/postgres:/var/lib/postgresql/data \
  -e POSTGRES_USER=pantheon_stg -e POSTGRES_DB=pantheon_staging \
  -e POSTGRES_PASSWORD_FILE=/run/password {PG_IMAGE}
for i in {{1..60}}; do
  if {STG_EXEC} pg_isready -h 127.0.0.1 -q; then exit 0; fi
  sleep 1
done
exit 1
""", password)
        # Stream reviewed DDL and scrubbed data on stdin, never in SSH argv.
        self.remote(f"cat > /run/schema.sql; echo '{digest(schema)[7:]}  /run/schema.sql' | sha256sum -c -; "
                    f"{STG_EXEC}{PSQL} < /run/schema.sql", schema)
        sample = canonical(seed["tables"][EVENTS]).hex()
        self.remote(STG_EXEC + PSQL, f"""
INSERT INTO public.telemetry_events
SELECT * FROM json_populate_recordset(NULL::public.telemetry_events,
  convert_from(decode('{sample}','hex'),'UTF8')::json);
SELECT setval(pg_get_serial_sequence('public.telemetry_events','ingested_seq'),
              max(ingested_seq)) FROM public.telemetry_events;
""".encode())
        catalog = json.loads(self.remote(STG_EXEC + PSQL, CATALOG_SQL.encode()))
        require(catalog == seed["catalog"], "restored catalog differs from Dev")
        # The sanitizer has already validated every qualified relation name.
        queries = [
            f"""SELECT '{name}', COALESCE(json_agg(row_to_json(t)), '[]'::json)
                FROM "{name.replace('.', '"."')}" t""" for name in sorted(catalog)
        ]
        sql = "SELECT json_object_agg(k,v) FROM (" + " UNION ALL ".join(queries) + ") s(k,v);"
        tables = json.loads(self.remote(STG_EXEC + PSQL, sql.encode()))
        meta = json.loads(self.remote(f"umask 077; cat > /seed/{METADATA}; cat /seed/{METADATA}",
                                     canonical(seed["metadata"])))
        require(meta == seed["metadata"], "disk metadata mismatch")
        verify({"metadata": meta, "tables": tables, "catalog": catalog}, meta["snapshot_name"], schema, now())
        self.remote("docker stop -t 60 seed-db; test \"$(docker inspect -f '{{.State.ExitCode}}' seed-db)\" = 0; "
                    "docker rm seed-db; sync; umount /seed")


def live(args, created):
    check_environment()
    require(os.environ.get("STAGING_POSTGRES_PASSWORD_GSM_NAME", args.password_secret) == args.password_secret,
            "conflicting staging password secret")
    name = args.snapshot_name
    check_inventory(name)
    before_project_meta = staging_project_metadata()
    metadata_checked_clean = False
    try:
        schema, seed = export_dev(args, created)
        build = Build(created)
        print(f"Staging seed build {build.token}", file=sys.stderr)
        with ExitStack() as candidate:
            with ExitStack() as temporary:
                disk = build.provision(temporary, name)
                build.populate(args.password_secret, schema, seed)
                require(resources("disks")[disk["name"]]["id"] == disk["id"], "data disk changed")
                snapshot = build.create(candidate, "snapshots", name, f"--source-disk={disk['name']}",
                                        f"--source-disk-zone={ZONE}", "--storage-location=asia-east1",
                                        ttl=args.retention_days * 86400)
                require(snapshot["status"] == "READY" and snapshot["sourceDiskId"] == disk["id"]
                        and snapshot["sourceDisk"] == disk["selfLink"], "invalid snapshot readback")
            verify(seed, name, schema, now())
            check_staging_project_metadata_unchanged(before_project_meta)
            metadata_checked_clean = True
            candidate.pop_all()
        return seed["metadata"]
    finally:
        if not metadata_checked_clean:
            check_staging_project_metadata_unchanged(before_project_meta)


def main(argv=None):
    try:
        args = arguments(argv)
        created = now()
        check_name(args.snapshot_name, created)
        if args.dry_run:
            meta = offline(args.snapshot_name, args.retention_days, created, args.output)
        else:
            meta = live(args, created)
        print(json.dumps(meta, sort_keys=True))
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        print(f"Seed build failed ({type(exc).__name__}). Check inventory before retrying.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    raise SystemExit(main())
