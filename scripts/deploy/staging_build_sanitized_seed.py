#!/usr/bin/env python3
"""Build a bounded Dev Postgres seed for ephemeral staging, or rehearse offline."""
from __future__ import annotations

import argparse
import base64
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
import stat
import subprocess
import sys
import tempfile
import time

if __package__:
    from . import staging_sanitize as sanitizer
else:
    import staging_sanitize as sanitizer


DEV = "pantheon-dev-20260902"
VM = "pantheon-dev-deploy"
VM_ID = "7359126697477292303"
DEV_SSH_HOST = "35.194.154.62"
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
SSH_KEY_TYPES = frozenset({
    "ssh-ed25519",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "ssh-rsa",
    "sk-ssh-ed25519@openssh.com",
    "sk-ecdsa-sha2-nistp256@openssh.com",
})
SSH_USER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
Error = sanitizer.SanitizationError


def require(ok, reason):
    if not ok:
        raise Error(reason)


def now():
    return datetime.now(timezone.utc)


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
    parser.add_argument("--dev-ssh-user",
                        help="Dev SSH username (must match DEV_DEPLOY_SSH_USER if set)")
    parser.add_argument("--dev-ssh-key-file", type=Path,
                        help="existing registered Dev SSH private key file")
    parser.add_argument("--dev-known-hosts-file", type=Path,
                        help="pinned OpenSSH known_hosts file for Dev")
    parser.add_argument("--source-environment", choices=[SOURCE], default=SOURCE)
    parser.add_argument("--source-project", choices=[DEV], default=DEV)
    parser.add_argument("--source-host", choices=[VM], default=VM)
    parser.add_argument("--project", choices=[STAGING], default=STAGING)
    parser.add_argument("--zone", choices=[ZONE], default=ZONE)
    args = parser.parse_args(argv)
    if args.dry_run:
        require(args.output and args.schema_sha256 is None and args.password_secret is None
                and args.postgres_image is None and args.dev_ssh_user is None
                and args.dev_ssh_key_file is None and args.dev_known_hosts_file is None,
                "dry-run requires only --output")
    else:
        require(args.output is None and sanitizer.SHA256_PREFIXED_RE.fullmatch(args.schema_sha256 or ""),
                "live requires a pinned schema and no fixture")
        require(re.fullmatch(r"pantheon-(?:staging|stg)-postgres-password", args.password_secret or ""),
                "expected isolated staging password secret")
    return args


def check_environment():
    for key, expected in (("DEV_GCP_DEPLOY_PROJECT_ID", DEV), ("DEV_VM", VM), ("DEV_ZONE", ZONE),
                          ("DEV_DEPLOY_SSH_HOST", DEV_SSH_HOST),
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


def remote_identity_guard(project, host, instance_id):
    require(str(instance_id).isdecimal(), "missing instance ID")
    # Check the GCE identity inside the session too, before using the local
    # Unix socket or formatting a device. No caller-provided DSN or SSH target.
    return f"""
set -euo pipefail
meta() {{ curl --noproxy '*' -fsS --max-time 5 -H 'Metadata-Flavor: Google' "http://169.254.169.254/computeMetadata/v1/$1"; }}
test "$(meta project/project-id)" = {project}
test "$(meta instance/name)" = {host}
test "$(meta instance/id)" = {instance_id}
"""


def staging_ssh(host, instance_id, command, data=b""):
    require(re.fullmatch("stg-seed-[0-9a-f]{24}", host or ""), "unexpected staging SSH target")
    guard = remote_identity_guard(STAGING, host, instance_id)
    return cloud(STAGING, "compute", "ssh", host, f"--zone={ZONE}", "--tunnel-through-iap",
                 f"--ssh-key-expire-after={SSH_KEY_EXPIRE_AFTER}",
                 "--command=bash -c " + shlex.quote(guard + command), data=data, timeout=600)


def parse_public_key_blob(text):
    require(isinstance(text, str) and "\n" not in text and "\r" not in text, "invalid SSH public key")
    parts = text.strip().split()
    require(len(parts) >= 2, "invalid SSH public key")
    key_type, key_blob = parts[0], parts[1]
    require(key_type in SSH_KEY_TYPES, "unsupported SSH key type")
    try:
        decoded = base64.b64decode(key_blob.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError):
        raise Error("invalid SSH public key blob") from None
    require(len(decoded) >= 16, "invalid SSH public key blob")
    return key_type, key_blob


def extract_pinned_known_hosts(raw_text, host=DEV_SSH_HOST):
    require(isinstance(raw_text, str), "invalid Dev known_hosts")
    entries = []
    seen = set()
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        require(not stripped.startswith("@"), "unsupported known_hosts marker")
        tokens = stripped.split()
        require(len(tokens) >= 3, "invalid known_hosts entry")
        patterns = tokens[0].split(",")
        for pattern in patterns:
            require(bool(pattern) and "*" not in pattern and "?" not in pattern
                    and not pattern.startswith("!"),
                    "wildcard or negated known_hosts entry rejected")
        if host in patterns:
            key_type, key_blob = parse_public_key_blob(f"{tokens[1]} {tokens[2]}")
            canonical_entry = f"{host} {key_type} {key_blob}"
            if canonical_entry not in seen:
                seen.add(canonical_entry)
                entries.append(canonical_entry)
    require(entries, "missing pinned Dev host key")
    return entries


def parse_iso8601_utc(value):
    require(isinstance(value, str) and bool(value.strip()), "invalid timestamp")
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        raise Error("invalid timestamp") from None
    require(dt.tzinfo is not None, "timestamp must include timezone")
    return dt.astimezone(timezone.utc)


def _require_utc(dt):
    require(isinstance(dt, datetime) and dt.tzinfo is not None, "timestamp must include timezone")
    return dt.astimezone(timezone.utc)


def _utc_epoch_usec(dt):
    utc = _require_utc(dt)
    delta = utc - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _require_regular_path(raw_path, label, *, private=False):
    require(isinstance(raw_path, str) and bool(raw_path)
            and "\n" not in raw_path and "\r" not in raw_path and "\x00" not in raw_path,
            f"invalid {label}")
    path = Path(raw_path)
    require(path.is_absolute(), f"{label} must be an absolute path")
    require(not path.is_symlink(), f"{label} cannot be a symlink")
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode), f"{label} must be a regular file")
    require(info.st_size > 0, f"{label} is empty")
    if private:
        require((stat.S_IMODE(info.st_mode) & 0o077) == 0,
                f"{label} must not be group/world accessible")
    return path


def _read_private_key_bytes(raw_path):
    text_path = str(raw_path) if isinstance(raw_path, Path) else raw_path
    require(isinstance(text_path, str) and bool(text_path)
            and "\n" not in text_path and "\r" not in text_path and "\x00" not in text_path,
            "invalid Dev SSH key file")
    path = Path(text_path)
    require(path.is_absolute(), "Dev SSH key file must be an absolute path")
    require(not path.is_symlink(), "Dev SSH key file cannot be a symlink")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode), "Dev SSH key file must be a regular file")
        require(info.st_size > 0, "Dev SSH key file is empty")
        require(info.st_size <= 1024 * 1024, "Dev SSH key file is too large")
        require((stat.S_IMODE(info.st_mode) & 0o077) == 0,
                "Dev SSH key file must not be group/world accessible")
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            require(total <= 1024 * 1024, "Dev SSH key file is too large")
            chunks.append(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    require(len(data) > 0, "Dev SSH key file is empty")
    return path, data


def _write_private_temp_file(directory, name, data):
    target = Path(directory) / name
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return target


def read_public_key(key_file):
    env = {"PATH": os.environ.get("PATH", ""), "SSH_ASKPASS_REQUIRE": "never"}
    if "LD_LIBRARY_PATH" in os.environ:
        env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
    out = subprocess.run(
        ["ssh-keygen", "-y", "-P", "", "-f", str(key_file)],
        stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=30, env=env,
    ).stdout
    try:
        text = out.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise Error("invalid SSH public key") from None
    return parse_public_key_blob(text)


def resolve_dev_ssh_config(user=None, key_file=None, known_hosts_file=None):
    env_user = os.environ.get("DEV_DEPLOY_SSH_USER")
    if user is not None:
        require(isinstance(user, str) and bool(user), "invalid Dev SSH user")
    if "DEV_DEPLOY_SSH_USER" in os.environ:
        require(bool(env_user), "invalid Dev SSH user")
    if user is not None and env_user is not None:
        require(user == env_user, "conflicting Dev SSH user")
    resolved_user = user if user is not None else env_user
    if resolved_user is not None:
        require(SSH_USER_RE.fullmatch(resolved_user), "invalid Dev SSH user")

    env_key = os.environ.get("DEV_DEPLOY_SSH_KEY_FILE")
    cli_key = str(key_file) if key_file is not None else None
    if cli_key is not None and env_key is not None:
        require(cli_key == env_key, "conflicting Dev SSH key file")
    resolved_key = cli_key if cli_key is not None else env_key
    require(resolved_key is not None and bool(resolved_key), "missing Dev SSH key file")
    key_path, key_bytes = _read_private_key_bytes(resolved_key)

    env_kh_file = os.environ.get("DEV_DEPLOY_SSH_KNOWN_HOSTS_FILE")
    cli_kh_file = str(known_hosts_file) if known_hosts_file is not None else None
    if cli_kh_file is not None and env_kh_file is not None:
        require(cli_kh_file == env_kh_file, "conflicting Dev known_hosts file")
    resolved_kh_file = cli_kh_file if cli_kh_file is not None else env_kh_file

    has_env_kh_text = "DEV_DEPLOY_SSH_KNOWN_HOSTS" in os.environ
    env_kh_text = os.environ.get("DEV_DEPLOY_SSH_KNOWN_HOSTS")
    if has_env_kh_text:
        require(bool(env_kh_text), "missing Dev known_hosts")

    file_entries = None
    if resolved_kh_file is not None:
        kh_path = _require_regular_path(resolved_kh_file, "Dev known_hosts file")
        file_entries = extract_pinned_known_hosts(kh_path.read_text(encoding="utf-8"), DEV_SSH_HOST)

    env_entries = None
    if has_env_kh_text:
        env_entries = extract_pinned_known_hosts(env_kh_text, DEV_SSH_HOST)

    if file_entries is not None and env_entries is not None:
        require(set(file_entries) == set(env_entries), "conflicting Dev known_hosts entries")
    pinned_entries = file_entries if file_entries is not None else env_entries
    require(pinned_entries, "missing pinned Dev host key")

    with tempfile.TemporaryDirectory(prefix="pantheon-dev-key-") as key_dir:
        staged_key = _write_private_temp_file(key_dir, "id_dev", key_bytes)
        pubkey = read_public_key(staged_key)
    return {
        "user": resolved_user,
        "key_file": key_path,
        "public_key": pubkey,
        "pinned_known_hosts": pinned_entries,
    }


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


def dev_metadata_snapshot():
    vm = json.loads(cloud(DEV, "compute", "instances", "describe", VM, f"--zone={ZONE}", "--format=json"))
    require(isinstance(vm, dict)
            and vm.get("selfLink") == resource_link(DEV, "instances", VM)
            and vm.get("id") == VM_ID
            and vm.get("name") == VM
            and vm.get("status") == "RUNNING",
            "unexpected Dev instance")
    vm_meta = vm.get("metadata")
    require(isinstance(vm_meta, dict), "missing Dev VM metadata")
    vm_fp = vm_meta.get("fingerprint")
    require(isinstance(vm_fp, str) and bool(vm_fp), "missing Dev VM metadata fingerprint")
    vm_items = metadata_map(vm_meta, "invalid Dev VM metadata")

    info = json.loads(cloud(DEV, "compute", "project-info", "describe", "--format=json"))
    require(isinstance(info, dict) and info.get("name") == DEV, "unexpected Dev project info")
    proj_meta = info.get("commonInstanceMetadata")
    require(isinstance(proj_meta, dict), "missing Dev project metadata")
    proj_fp = proj_meta.get("fingerprint")
    require(isinstance(proj_fp, str) and bool(proj_fp), "missing Dev project metadata fingerprint")
    proj_items = metadata_map(proj_meta, "invalid Dev project metadata")
    return {
        "vm": {"fingerprint": vm_fp, "items": vm_items},
        "project": {"fingerprint": proj_fp, "items": proj_items},
    }


def check_dev_metadata_unchanged(before):
    require(dev_metadata_snapshot() == before, "Dev metadata changed")


def _parse_metadata_bool(value, reason):
    lowered = value.lower()
    require(lowered in ("true", "false"), reason)
    return lowered == "true"


def effective_dev_os_login(snapshot):
    vm_items = snapshot["vm"]["items"]
    if "enable-oslogin" in vm_items:
        return _parse_metadata_bool(vm_items["enable-oslogin"], "invalid Dev VM enable-oslogin value")
    proj_items = snapshot["project"]["items"]
    if "enable-oslogin" in proj_items:
        return _parse_metadata_bool(proj_items["enable-oslogin"], "invalid Dev project enable-oslogin value")
    return False


def verify_dev_metadata_ssh_key(snapshot, pubkey, user, at=None):
    require(isinstance(user, str) and bool(user) and SSH_USER_RE.fullmatch(user),
            "missing or invalid Dev SSH user")
    checked_at = _require_utc(now() if at is None else at)
    vm_items = snapshot["vm"]["items"]
    blocked = False
    if "block-project-ssh-keys" in vm_items:
        blocked = _parse_metadata_bool(
            vm_items["block-project-ssh-keys"], "invalid Dev VM block-project-ssh-keys value"
        )
    sources = []
    if "ssh-keys" in vm_items:
        sources.append(vm_items["ssh-keys"])
    if not blocked and "ssh-keys" in snapshot["project"]["items"]:
        sources.append(snapshot["project"]["items"]["ssh-keys"])
    saw_expired = False
    for raw_keys in sources:
        for line in raw_keys.splitlines():
            stripped = line.strip()
            if not stripped or ":" not in stripped:
                continue
            entry_user, rest = stripped.split(":", 1)
            if entry_user != user:
                continue
            parts = rest.strip().split(None, 2)
            if len(parts) < 2:
                continue
            if (parts[0], parts[1]) != pubkey:
                continue
            if len(parts) == 3 and (
                parts[2] == "google-ssh" or parts[2].startswith(("google-ssh ", "google-ssh\t"))
            ):
                payload_text = parts[2][len("google-ssh"):].strip()
                try:
                    payload = json.loads(payload_text)
                except ValueError:
                    continue
                if not isinstance(payload, dict) or not isinstance(payload.get("expireOn"), str):
                    continue
                try:
                    expire_dt = parse_iso8601_utc(payload["expireOn"])
                except Error:
                    continue
                if expire_dt > checked_at:
                    return user
                saw_expired = True
                continue
            return user
    if saw_expired:
        raise Error("Dev SSH key is expired")
    raise Error("Dev SSH key is not registered")


def verify_dev_os_login_key(pubkey, requested_user, at=None):
    profile = json.loads(cloud(DEV, "compute", "os-login", "describe-profile", "--format=json"))
    require(isinstance(profile, dict), "invalid Dev OS Login profile")
    ssh_keys = profile.get("sshPublicKeys")
    require(isinstance(ssh_keys, dict), "missing Dev OS Login sshPublicKeys")
    checked_at = now() if at is None else at
    at_usec = _utc_epoch_usec(checked_at)
    saw_expired = False
    matched_valid = False
    for entry in ssh_keys.values():
        if not isinstance(entry, dict) or not isinstance(entry.get("key"), str):
            continue
        try:
            parsed = parse_public_key_blob(entry["key"].strip())
        except Error:
            continue
        if parsed != pubkey:
            continue
        if "expirationTimeUsec" in entry and entry["expirationTimeUsec"] not in (None, ""):
            raw = entry["expirationTimeUsec"]
            if isinstance(raw, bool) or not re.fullmatch(r"[0-9]+", str(raw)):
                continue
            if int(str(raw)) > at_usec:
                matched_valid = True
                break
            saw_expired = True
            continue
        matched_valid = True
        break
    if not matched_valid:
        if saw_expired:
            raise Error("Dev OS Login SSH key is expired")
        raise Error("Dev OS Login SSH key is not registered")

    accounts = profile.get("posixAccounts")
    require(isinstance(accounts, list), "missing Dev OS Login posixAccounts")
    linux_users = set()
    primary_user = None
    for account in accounts:
        if not isinstance(account, dict):
            continue
        os_type = account.get("operatingSystemType")
        if os_type not in (None, "LINUX"):
            continue
        username = account.get("username")
        if not isinstance(username, str) or not SSH_USER_RE.fullmatch(username):
            continue
        linux_users.add(username)
        if account.get("primary") is True and primary_user is None:
            primary_user = username
    if requested_user is not None:
        require(requested_user in linux_users, "Dev OS Login POSIX account mismatch")
        return requested_user
    require(primary_user is not None, "missing primary Dev OS Login POSIX account")
    return primary_user


def run_dev_ssh(user, key_file, pinned_known_hosts, remote_script, data=b"", timeout=600):
    proxy_cmd = shlex.join([
        "gcloud", f"--project={DEV}", "--quiet", "compute", "start-iap-tunnel",
        VM, "22", "--listen-on-stdin", f"--zone={ZONE}",
    ])
    with tempfile.TemporaryDirectory(prefix="pantheon-dev-ssh-") as tmpdir:
        known_hosts_path = Path(tmpdir) / "known_hosts"
        fd = os.open(known_hosts_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(pinned_known_hosts) + "\n")
        return subprocess.run(
            [
                "ssh",
                "-F", "/dev/null",
                "-i", str(key_file),
                "-T",
                "-o", "BatchMode=yes",
                "-o", "IdentitiesOnly=yes",
                "-o", "StrictHostKeyChecking=yes",
                "-o", "GlobalKnownHostsFile=/dev/null",
                "-o", f"UserKnownHostsFile={known_hosts_path}",
                "-o", f"HostKeyAlias={DEV_SSH_HOST}",
                "-o", "CheckHostIP=no",
                "-o", "ForwardAgent=no",
                "-o", "ForwardX11=no",
                "-o", "PermitLocalCommand=no",
                "-o", "ControlMaster=no",
                "-o", "ControlPath=none",
                "-o", "ConnectTimeout=30",
                "-o", "ServerAliveInterval=30",
                "-o", "ServerAliveCountMax=4",
                "-o", "LogLevel=ERROR",
                "-o", f"ProxyCommand={proxy_cmd}",
                "--",
                f"{user}@{DEV_SSH_HOST}",
                "bash -c " + shlex.quote(remote_script),
            ],
            input=data, capture_output=True, check=True, timeout=timeout,
        ).stdout


def dev_ssh(command, data=b"", *, config=None):
    cfg = config if config is not None else resolve_dev_ssh_config()
    _, key_bytes = _read_private_key_bytes(cfg["key_file"])
    with tempfile.TemporaryDirectory(prefix="pantheon-dev-key-") as key_dir:
        staged_key = _write_private_temp_file(key_dir, "id_dev", key_bytes)
        current_pubkey = read_public_key(staged_key)
        require(current_pubkey == cfg["public_key"], "Dev SSH key changed")
        before_meta = dev_metadata_snapshot()
        if effective_dev_os_login(before_meta):
            ssh_user = verify_dev_os_login_key(current_pubkey, cfg["user"])
        else:
            ssh_user = verify_dev_metadata_ssh_key(before_meta, current_pubkey, cfg["user"])
        guard = remote_identity_guard(DEV, VM, VM_ID)
        try:
            return run_dev_ssh(
                ssh_user, staged_key, cfg["pinned_known_hosts"], guard + command, data=data
            )
        finally:
            check_dev_metadata_unchanged(before_meta)


def dev_schema(*, config=None):
    """Read the same schema-only material for prior review and for the build."""
    check_environment()
    return normalized_schema(dev_ssh(DEV_EXEC + DUMP, config=config))


def export_dev(args, created, *, config=None):
    cfg = config if config is not None else resolve_dev_ssh_config(
        user=args.dev_ssh_user,
        key_file=args.dev_ssh_key_file,
        known_hosts_file=args.dev_known_hosts_file,
    )
    schema = dev_schema(config=cfg)
    require(digest(schema) == args.schema_sha256, "unreviewed Dev schema")
    sql = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL TIME ZONE 'UTC';\n"
    raw = dev_ssh(DEV_EXEC + PSQL, (sql + CATALOG_SQL + SAMPLE_SQL + "COMMIT;").encode(), config=cfg)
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
        return staging_ssh(self.host, self.vm_id,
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
    dev_config = resolve_dev_ssh_config(
        user=args.dev_ssh_user,
        key_file=args.dev_ssh_key_file,
        known_hosts_file=args.dev_known_hosts_file,
    )
    name = args.snapshot_name
    check_inventory(name)
    before_project_meta = staging_project_metadata()
    metadata_checked_clean = False
    try:
        schema, seed = export_dev(args, created, config=dev_config)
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
