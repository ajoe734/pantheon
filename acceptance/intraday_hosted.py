"""Offline W5 receipt check for INTRADAY-HOSTED-ACCEPTANCE-20261111 (built by ...-DEV).

Read-only over one receipt directory of unmodified native readbacks. No network, no
scheduling, no writes, no recomputation standing in for a recorded fill. Anything
absent stays ``unproven`` and names the missing original. Exit 0 only for ``passed``.

Receipt directory (native owner outputs, copied as they are):

* ``identity/deployment.json``  frontend ``/deployment.json``
* ``identity/version.json``     BFF ``/bff/version``
* ``mount.json``                ``intraday_store.measure_mount(store_root)`` run on the host
* ``store/``                    the ``INTRADAY_STORE_ROOT`` tree (normalized/tw_price_1m*,
                                reconciliation sidecars, quarantine records)
* ``chains/<name>/``            ``decision.json`` (decision record), ``pending.json``
                                (``<id>#intraday-pending``), ``settlement.json``
                                (``<id>#intraday-settlement``), ``grade.json``
                                (``<id>#intraday-grade``)
* ``live_intraday.json``        the ``no_live_intraday_feed`` unavailable readback

Rules: SD_INTRADAY_MINUTE_BARS section 6.3, 6.4 and 9 (W5); DEV_PLAN section 4 (W5).
"""
from __future__ import annotations

import argparse
from collections import Counter
import gzip
import json
import math
import re
import sys
from functools import lru_cache
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from services.execution.lean_runtime.instrument_candidates import (
    TAIPEI_TZ,
    normalize_underlying_code,
    in_regular_session,
    is_trading_day,
    next_trading_day,
    session_bounds as _session_bounds,
    submission_cutoff,
)
from services.execution.lean_runtime.intraday_settlement import (
    GRADE_DONE,
    INTRADAY_FREQUENCIES,
    SETTLEMENT_MODE,
    STATUS_PENDING,
    STATUS_SETTLED,
    bars_per_session,
    frequency_minutes,
    parse_ts,
)

from services.source_ingestion.connectors.finmind_taiwan import (
    FINMIND_KBAR_DATASET, FinMindTaiwanKBarAdapter, _stable_hash)
from services.research.intraday_bars import IntradayBarsError, aggregate_session
from services.source_ingestion.intraday_backfill import kbar_publication_time
from urllib.parse import urlparse

from services.source_ingestion.intraday_reconcile import (
    BASIS_CLOSING_REPORT,
    BASIS_OFFICIAL_MINUS_COMPONENTS,
    BASIS_OFFICIAL_TOTAL,
    CLOSING_REPORT_UNAVAILABLE_REASONS,
    KIND_REJUDGEMENT_FAILED,
    OPERATOR_BASIS_DECISION_DATE,
    OUTCOME_CONFLICT,
    OUTCOME_FAIL,
    QUARANTINE_RESOLUTION_SCHEMA,
    REJUDGE_FAIL_RESOLUTION,
    REJUDGE_RESOLUTION,
    _COLLECTOR_HOST_MARKET,
    _COLLECTOR_SOURCE_MARKET,
    OfficialRow, PRICE_FIELDS, RECONCILED_DIR, SHARES_PER_LOT, _fmt, _normalize_market, _recovery_timestamp,
    aggregate_minutes, evaluate_aggregate, is_close_capture_bundle_run_id, is_rejudgement_eligible,
    load_config, read_reconciled_rows, RECORD_SCHEMA)
from services.source_ingestion.intraday_snapshot_projection import MINUTE_CONNECTOR_ID, MINUTE_SOURCE_ID
from services.source_ingestion.intraday_store import (
    CONTENT_FIELDS, DATASET, MANIFEST_SCHEMA, QUARANTINE_DIR, STATUS_QUARANTINED, IntradayStore, IntradayStoreError,
    _canonical, _gz_bytes, _sha256)


@lru_cache(maxsize=None)
def session_bounds(day):
    """Memoized governed session bounds (pure per date; avoids re-reading the holiday catalog per row)."""
    return _session_bounds(day)


MIN_SESSIONS = 20
DEPLOY_STATES = {"accepted", "functional-accepted"}
NO_LIVE = "no_live_intraday_feed"
BAR_CORE = ("symbol", "session_date", "bar_start", "bar_end", "open", "high", "low", "close", "volume")
PAPER_PRODUCER = "paper-signal-producer"
QUARANTINE_SCHEMA = "tw_price_1m_quarantine.v1"
READMIT_RESOLUTION = "refetch_reconciled_pass"
REPLAY_MARKS = ("replay", "is_replay", "replay_run")


class Unproven(ValueError):
    """Fixed diagnostic code; ``missing`` names an absent original."""

    def __init__(self, code, missing=None):
        super().__init__(code)
        self.code, self.missing = code, missing


def as_list(value):
    return [] if not value else ([value] if isinstance(value, str) else list(value))


def need(condition, code):
    if not condition:
        raise Unproven(code)


def pairs(items, native_truncated=False):
    """``truncated`` is a native grade field (closing-session cut), never a receipt cut there."""
    obj = dict(items)
    need(len(items) == len(obj), "duplicate_key")
    need(not obj.get("has_more") and (native_truncated or not obj.get("truncated")), "truncated_receipt")
    return obj


def read_json(path, label, native_truncated=False):
    if not path.is_file():
        raise Unproven("missing_original", label)
    try:
        value = json.loads(path.read_text(encoding="utf-8"),
                           object_pairs_hook=lambda items: pairs(items, native_truncated))
    except ValueError as exc:
        if isinstance(exc, Unproven):
            raise
        raise Unproven("unreadable_" + label) from exc
    need(isinstance(value, dict), "not_an_object_" + label)
    return value


def strict_loads(raw):
    """json.loads that refuses a duplicate key anywhere: the native reader would silently keep the last one."""
    def hook(items):
        obj = dict(items)
        need(len(items) == len(obj), "duplicate_key")
        return obj
    try:
        return json.loads(raw, object_pairs_hook=hook)
    except Unproven:
        raise
    except ValueError as exc:
        raise Unproven("unreadable_native_original") from exc


def read_gz_strict(path):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return [strict_loads(line) for line in handle if line.strip()]
    except (OSError, EOFError) as exc:
        raise Unproven("unreadable_native_original") from exc


def ts(value):
    try:
        return parse_ts(value)
    except ValueError as exc:
        raise Unproven("invalid_or_missing_time") from exc


def recovery_ts(value, missing=None):
    """Strict recovery instant matching ``intraday_reconcile._recovery_timestamp``."""
    parsed = _recovery_timestamp(value)
    if parsed is None:
        raise Unproven("invalid_or_missing_time", missing)
    return parsed


def text(value, code):
    need(isinstance(value, str) and value.strip() and value == value.strip(), code)
    return value


def replay_nodes(node):
    """Every nested object of a native record; a replay mark at any depth is not evidence."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from replay_nodes(value)
    elif isinstance(node, list):
        for value in node:
            yield from replay_nodes(value)


def no_replay_marks(*records):
    for top in records:
        for node in replay_nodes(top):
            for mark in REPLAY_MARKS:
                need(not node.get(mark), "replay_not_evidence")
            for key in ("mode", "run_mode", "label", "evidence_mode", "settlement_mode", "environment"):
                need(str(node.get(key)).lower() != "replay", "replay_not_evidence")
            need(node.get("live_or_paper_evidence") is not False, "replay_not_evidence")


def not_replay(*records):
    no_replay_marks(*records)
    for record in records:
        need(record.get("settlement_mode") in (None, SETTLEMENT_MODE), "settlement_mode_conflict")
        meta = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        for mark in REPLAY_MARKS:
            need(not record.get(mark) and not meta.get(mark), "replay_not_evidence")
        for key in ("mode", "run_mode", "label", "evidence_mode", "environment"):
            need("replay" not in (str(record.get(key)), str(meta.get(key))), "replay_not_evidence")
        # paper_signal_producer stamps binding.environment (paper); anything else is not paper evidence
        need(record.get("environment") in (None, "paper") and meta.get("environment") in (None, "paper"),
             "environment_not_paper")
        # a parked decision_out is still pending: no settled status on it
        need(meta.get("settlement_status") in (None, STATUS_PENDING) and record.get("settlement_status") in (None, STATUS_PENDING),
             "decision_out_already_settled")
        # native paper_signal_producer metadata field: replay is never evidence, nothing else may contradict the mode
        need(meta.get("settlement_mode") != "replay", "replay_not_evidence")
        need(meta.get("settlement_mode") in (None, SETTLEMENT_MODE), "settlement_mode_conflict")
        # alpha_templates.evaluator stamps replays live_or_paper_evidence=False
        need(record.get("live_or_paper_evidence") is not False and meta.get("live_or_paper_evidence") is not False,
             "replay_not_evidence")


# ------------------------------------------------------------------ identity and mount
SHA40 = re.compile(r"[0-9a-f]{40}")


def sha_of(manifest, keys, nested, code):
    """One complete lowercase SHA; every present alias must agree (mirrors capture_frontend)."""
    found = [manifest[k] for k in keys if k in manifest]
    if nested[0] in manifest:  # a present nested section must itself name its SHA (fetch_dev_artifact_evidence)
        need(isinstance(manifest[nested[0]], dict) and nested[1] in manifest[nested[0]], code)
        found.append(manifest[nested[0]][nested[1]])
    need(found, code)
    need(all(isinstance(v, str) and SHA40.fullmatch(v) for v in found) and len(set(found)) == 1, code)
    return found[0]


def check_identity(root, expected_backend=None, expected_frontend=None):
    absent = [f"identity/{n}.json" for n in ("deployment", "version") if not (root / "identity" / (n + ".json")).is_file()]
    if absent:
        raise Unproven("missing_original", absent)
    manifest = read_json(root / "identity" / "deployment.json", "identity/deployment.json")
    version = read_json(root / "identity" / "version.json", "identity/version.json")
    no_replay_marks(manifest, version)  # native originals, checked before any value is read from them
    need(manifest.get("schemaVersion") == 1 and manifest.get("app") == "execute-plans"
         and manifest.get("repository") == "ajoe734/execute-plans" and manifest.get("sourceBranch") == "dev",
         "manifest_not_formal_dev")
    need(manifest.get("bffCommitEvidence") is True, "bff_commit_evidence_missing")
    need(manifest.get("deploymentState") in DEPLOY_STATES, "deployment_not_accepted")
    backend = sha_of(manifest, ("bffCommit", "bffSourceCommitSha"), ("bff", "sourceCommitSha"), "missing_or_ambiguous_bff_sha")
    frontend = sha_of(manifest, ("frontendSha", "commit"), ("frontend", "commitSha"), "missing_or_ambiguous_frontend_sha")
    # auto_deploy_dev_pair coherent_served: the admission record of each layer must carry the served SHA
    admission = manifest.get("releaseAdmission")
    need(isinstance(admission, dict), "release_admission_missing")
    for layer, served in (("backend", backend), ("frontend", frontend)):
        need(isinstance(admission.get(layer), dict) and admission[layer].get("commitSha") == served,
             "release_admission_sha_mismatch")
    need(version.get("source_commit_sha") == backend, "fe_bff_pair_mismatch")
    # auto_deploy_dev_pair: the build mode must agree with the declared profile (never a write mode the profile forbids)
    profile = manifest.get("deploymentProfile", manifest.get("profile"))
    need(profile in ("read-only", "operator-live"), "deployment_profile_invalid")
    mode = manifest.get("buildMode")
    need(isinstance(mode, dict), "build_mode_missing")
    posture = version.get("config_posture")
    posture = posture if isinstance(posture, dict) else {}
    absent = [f"identity/deployment.json:buildMode.{k}" for k in ("VITE_BFF_MODE", "VITE_BFF_FALLBACK", "VITE_BFF_EMBEDDED_BEARER_TOKEN")
              if mode.get(k) in (None, "")]
    absent += [f"identity/version.json:config_posture.{k}" for k in ("auth_mode", "auth_stub") if posture.get(k) is None]
    if absent:
        raise Unproven("missing_native_fields", absent)
    need(mode.get("VITE_BFF_REAL_WRITES") == ("true" if profile == "operator-live" else "false")
         and mode.get("VITE_BFF_ALLOW_DEV_STUB_WRITES") == "false", "profile_build_mode_conflict")
    # auto_deploy_dev_pair.inspect_pair: live, strict, no embedded token, strict non-stub auth
    need(mode["VITE_BFF_MODE"] == "live" and mode["VITE_BFF_FALLBACK"] == "strict"
         and mode["VITE_BFF_EMBEDDED_BEARER_TOKEN"] == "false"
         and posture["auth_mode"] == "strict" and posture["auth_stub"] is False, "profile_auth_posture_inconsistent")
    need(expected_backend in (None, backend), "backend_not_expected")
    need(expected_frontend in (None, frontend), "frontend_not_expected")
    return {"backend_sha": backend, "frontend_sha": frontend}


def check_mount(root, expected_host=None, expected_store_path=None, now=None):
    mount = read_json(root / "mount.json", "mount.json")
    no_replay_marks(mount)
    for key in ("df_source", "df_mount", "hostname", "path", "measured_path", "measured_at"):
        text(mount.get(key), "mount_missing_" + key)
    need("df_error" not in mount, "mount_df_unavailable")  # native measure_mount stamps df_error when df failed
    size, avail = mount.get("df_size_bytes"), mount.get("df_avail_bytes")
    need(all(type(v) is int and v > 0 for v in (size, avail)) and avail <= size, "mount_capacity_invalid")
    need(now is None or ts(mount["measured_at"]) <= now, "future_time")
    need(expected_host and expected_store_path, "host_or_store_path_not_pinned")
    need(mount["hostname"] == expected_host, "mount_other_host")
    need(mount["df_mount"] != "/" and Path(mount["df_mount"]).is_absolute()
         and Path(mount["path"]).is_relative_to(mount["df_mount"]) and Path(mount["measured_path"]).is_absolute()
         and mount["measured_path"] != "/" and Path(mount["path"]).is_relative_to(mount["measured_path"])
         and Path(mount["measured_path"]).is_relative_to(mount["df_mount"]), "mount_unrelated_to_store")
    need(mount["path"] == expected_store_path, "mount_other_store_path")
    return {"hostname": mount["hostname"], "df_mount": mount["df_mount"],
            "df_size_bytes": size, "df_avail_bytes": avail}


# ------------------------------------------------------------------ sessions
def native(symbol):
    """Storage key only. A bare lookup code cannot establish an exchange."""
    return normalize_underlying_code(text(symbol, "missing_symbol"))


def check_published(row, fetched, *, parser=ts):
    """A supplier-given ``provider_published_at`` can never be later than the fetch; absent is not invented."""
    published = row.get("provider_published_at")
    if published is not None:
        parsed = parser(published)
        need(parsed <= fetched, "published_after_fetched")
        return parsed
    return None


def check_envelope_published(header, fetched, *, parser=ts):
    """Verify envelope/quota_meta ``provider_published_at`` against ``fetched`` and each other."""
    hdr_pub = check_published(header, fetched, parser=parser)
    quota = header.get("quota_meta")
    quota_pub = check_published(quota, fetched, parser=parser) if isinstance(quota, dict) else None
    if hdr_pub is not None and quota_pub is not None:
        need(hdr_pub == quota_pub, "raw_source_published_at_mismatch")
    return hdr_pub if hdr_pub is not None else quota_pub


def check_row_source_stamps(row, supplied_stamps, *, parser=ts):
    """Verify row ``fetched_at`` and explicit ``provider_published_at`` against the response(s) supplying that bar."""
    row_got = parser(row.get("fetched_at"))
    matches = [src_pub for src_got, src_pub in supplied_stamps if src_got == row_got]
    need(matches, "row_fetched_at_not_from_source")
    row_pub = check_published(row, row_got, parser=parser)
    if row_pub is not None:
        need(any(src_pub is None or src_pub == row_pub for src_pub in matches), "row_published_at_not_from_source")


def check_row_times(rows, record=None, *, parser=ts):
    need(rows, "no_reconciled_rows")
    for row in rows:
        need(row.get("replication_eligible") is True and row.get("waived") is False, "waived_not_evidence")
        need(row.get("dataset", "tw_price_1m") == "tw_price_1m", "not_minute_data")
        need(isinstance(row.get("bar_start"), str) and "T" in row["bar_start"], "daily_only_data")
        fetched, reconciled, available = (parser(row.get(k)) for k in ("fetched_at", "reconciled_at", "bar_availability_ts"))
        end = parser(row.get("bar_end"))
        need(fetched <= reconciled <= available and end <= available, "row_time_order")
        check_published(row, fetched, parser=parser)
        need(available > session_bounds(parser(row["bar_start"]).astimezone(TAIPEI_TZ).date())[1], "availability_before_close")
        if record is not None:
            need(available <= parser(record["bar_availability_ts"]), "row_availability_after_record")


def read_original_record(store_root, day, symbol):
    """The sidecar's own stamps, checked before any value derived from it."""
    label = f"reconciliation record {day}/{symbol}.json"
    path = Path(store_root) / RECONCILED_DIR / day / (symbol + ".json")
    rec = read_json(path, label)
    gaps = [f"{label}:{k}" for k in ("fetched_at", "reconciled_at", "bar_availability_ts", "official_available_at")
            if rec.get(k) in (None, "")]
    if gaps:
        raise Unproven("invalid_or_missing_time", ", ".join(gaps))
    need(rec.get("schema_version") == RECORD_SCHEMA, "reconciliation_schema_mismatch")
    need(rec.get("session_date") == day and rec.get("symbol") == symbol, "record_identity_mismatch")
    stamp_ts = recovery_ts if rec.get("kind") == "readmitted" else ts
    for k in ("fetched_at", "reconciled_at", "bar_availability_ts", "official_available_at"):
        stamp_ts(rec[k])
    return rec


def read_raw_envelope(path, label):
    try:
        lines = read_gz_strict(path)
    except Unproven as exc:
        if exc.code == "duplicate_key":
            raise
        raise Unproven("unreadable_native_raw_source", label) from exc
    need(lines and isinstance(lines[0], dict) and isinstance(lines[0].get("_envelope"), dict), "raw_envelope_invalid")
    return lines[0]["_envelope"], lines[1:]


def shard_rows(store, symbol, day):
    """Stored minute rows; a corrupt shard or a row without its stamp is a structured, named gap."""
    label = f"normalized/tw_price_1m/{day}/{symbol}"
    try:
        if store.symbol_day_status(symbol, day) != "accepted":
            rows = []
        else:
            shard = store.shard_path(symbol, day)
            rows = read_gz_strict(shard) if shard.exists() else []
    except Unproven as exc:
        if exc.code == "duplicate_key":
            raise
        raise Unproven("unreadable_minute_shard", f"{label}:shard") from exc
    except (OSError, EOFError, ValueError, IntradayStoreError) as exc:
        raise Unproven("unreadable_minute_shard", f"{label}:shard") from exc
    # the stored original itself must never carry a waiver or an ineligibility the reader would overwrite
    for r in rows:
        need(isinstance(r, dict) and not r.get("waived") and r.get("replication_eligible") is not False, "waived_not_evidence")
    gaps = [f"{label}:row[{i}].{k}" for i, r in enumerate(rows)
            for k in ("bar_start", "fetched_at") if not isinstance(r, dict) or r.get(k) in (None, "")]
    if gaps:
        raise Unproven("invalid_or_missing_time", gaps)
    return rows


def read_manifest_strict(store, day):
    """The minute manifest original with a duplicate key refused (``store.read_manifest`` keeps the last one)."""
    label = f"normalized/tw_price_1m/{day}/manifest.json"
    mpath = store.manifest_path(day)
    if not mpath.exists():
        raise Unproven("missing_original", label)
    try:
        manifest = strict_loads(mpath.read_text(encoding="utf-8"))
    except Unproven as exc:
        if exc.code == "duplicate_key":
            raise
        raise Unproven("unreadable_minute_manifest", label) from exc
    except (OSError, ValueError) as exc:
        raise Unproven("unreadable_minute_manifest", label) from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("symbols", {}), dict):
        raise Unproven("unreadable_minute_manifest", label)
    need(manifest.get("schema_version") == MANIFEST_SCHEMA, "manifest_schema_mismatch")
    return manifest


def check_manifest_summary(manifest, label):
    """intraday_store._write_manifest's own day summary: counts and hash recomputed from the entries, never trusted."""
    symbols = manifest.get("symbols")
    if not isinstance(symbols, dict) or not all(isinstance(e, dict) for e in symbols.values()):
        raise Unproven("manifest_summary_mismatch", f"{label}/manifest.json:symbols")
    try:
        rows = sum(int(e.get("row_count") or 0) for e in symbols.values())
    except (TypeError, ValueError) as exc:
        raise Unproven("manifest_summary_mismatch", f"{label}/manifest.json:symbols") from exc
    gaps = [f"{label}/manifest.json:{k}" for k in ("symbol_count", "row_count", "content_hash") if manifest.get(k) in (None, "")]
    if gaps:
        raise Unproven("missing_native_fields", gaps)
    need(type(manifest["symbol_count"]) is int and manifest["symbol_count"] == len(symbols)
         and type(manifest["row_count"]) is int and manifest["row_count"] == rows, "manifest_summary_mismatch")
    want = _sha256(_canonical({s: [e.get("status"), e.get("content_hash")] for s, e in sorted(symbols.items())}))
    need(manifest["content_hash"] == want, "manifest_summary_mismatch")


def check_raw_norm_stats(header, norm):
    """Verify optional adapter normalization counts on a raw envelope against ``norm``."""
    for field in ("kept_bars", "dropped_malformed", "dropped_outside_session"):
        if field in header:
            val = header[field]
            need(type(val) is int and val == getattr(norm, field), "raw_source_stats_mismatch")


def check_store_origin(store, symbol, day, fetched):
    """Minute manifest, then every native raw envelope it cites, opened and re-hashed."""
    label = f"normalized/tw_price_1m/{day}"
    manifest = read_manifest_strict(store, day)
    need(manifest.get("dataset") == DATASET and manifest.get("session_date") == day, "manifest_not_minute_dataset")
    check_manifest_summary(manifest, label)
    entry = manifest["symbols"].get(symbol) if manifest.get("symbols") else None
    if not isinstance(entry, dict):
        raise Unproven("missing_original", f"{label}/manifest.json:symbols.{symbol}")
    need(entry.get("status") == "accepted" and not entry.get("waived")
         and entry.get("replication_eligible") is not False, "manifest_entry_not_accepted")
    no_replay_marks(entry, {k: v for k, v in manifest.items() if k != "symbols"})
    refs, want = entry.get("raw_responses") or [], entry.get("raw_response_hash")
    named = f"raw/tw_price_1m/{day}/{symbol}.raw.jsonl.gz"
    if not want or not isinstance(refs, list) or not refs:
        raise Unproven("missing_native_raw_source", named)
    raw_dir = store.raw_path(symbol, day).parent.resolve()
    seen, stamps, expected, supplied = set(), [], {}, {}
    floor = kbar_publication_time(date.fromisoformat(day))
    for ref in refs:
        rel = ref.get("path") if isinstance(ref, dict) else None
        raw = (Path(store.root) / rel) if isinstance(rel, str) and rel else None
        if raw is None or not raw.is_file():
            raise Unproven("missing_native_raw_source", named)
        need(raw.resolve().parent == raw_dir and raw.name.startswith(symbol + ".raw"), "raw_source_identity")
        header, raw_rows = read_raw_envelope(raw, str(rel))
        no_replay_marks(header, *raw_rows)  # original rows, before normalization; shared by D, D+1 and the count
        need(header.get("dataset") == FINMIND_KBAR_DATASET and header.get("symbol") == symbol
             and header.get("session_date") == day, "raw_source_identity")
        need(header.get("response_content_hash") == ref.get("hash") == _stable_hash({"rows": raw_rows}), "raw_source_hash_mismatch")
        need(type(header.get("raw_row_count")) is int and header.get("raw_row_count") == len(raw_rows),
             "raw_source_hash_mismatch")
        if header.get("fetched_at") in (None, ""):
            raise Unproven("invalid_or_missing_time", f"{rel}:_envelope.fetched_at")
        got = ts(header.get("fetched_at"))
        quota = header.get("quota_meta")  # intraday_backfill copies the supplier's own fetched_at here
        if isinstance(quota, dict) and quota.get("fetched_at") not in (None, ""):
            need(ts(quota["fetched_at"]) == got, "raw_source_fetched_at_mismatch")
        raw_pub = check_envelope_published(header, got)
        need(got >= floor, "fetched_before_publication")  # SD 6.4 step 1: KBar is published 15:50
        stamps.append(got)
        seen.add(ref["hash"])
        # The formal adapter re-parses the original rows; additive refetches only add minutes.
        norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
            raw_rows, symbol=symbol, session_date=day, fetched_at=header["fetched_at"],
            provider_published_at=header.get("provider_published_at"))
        check_raw_norm_stats(header, norm)
        need(not norm.conflicting_duplicates and not norm.unsupported_session_minutes, "raw_source_not_normalizable")
        need(norm.kept_bars > 0, "raw_source_without_bars")
        for record in norm.records:
            parsed = record.metadata["normalized_row"]
            core = tuple(parsed.get(k) for k in BAR_CORE)
            need(expected.setdefault(parsed["bar_start"], core) == core, "raw_source_conflict")
            supplied.setdefault(parsed["bar_start"], set()).add((got, raw_pub))
    need(want in seen, "raw_source_hash_mismatch")
    need(max(stamps) == fetched, "raw_source_fetched_at_mismatch")
    stored = shard_rows(store, symbol, day)
    shard = {r.get("bar_start"): tuple(r.get(k) for k in BAR_CORE) for r in stored}
    need(shard and shard == expected and entry.get("row_count") == len(expected), "raw_source_shard_mismatch")
    # Each stored row is stamped by the response that actually supplied that minute.
    for row in stored:
        check_row_source_stamps(row, supplied[row["bar_start"]], parser=ts)
    return entry


HEX64 = re.compile(r"[0-9a-f]{64}")


_UNSET = object()


def verify_official_ref(
    official,
    day,
    label,
    *,
    expected_sha=_UNSET,
    official_available_at=None,
    stamp_ts=ts,
    missing_code="missing_native_source_refs",
    hash_code="official_source_hash_mismatch",
    invalid_code="official_source_ref_invalid",
):
    """Verify one native official source_ref (run_files or daily_bars) against its session day."""
    is_dict = isinstance(official, dict)
    path = official.get("path") if is_dict else None
    line_sha = official.get("line_sha256") if is_dict else None
    gaps = []
    if expected_sha is not _UNSET and (not isinstance(expected_sha, str) or not expected_sha.strip()):
        gaps.append(f"{label}:official_row_hash")
    if not isinstance(path, str) or not path.strip():
        gaps.append(f"{label}:source_refs.official.path")
    if not isinstance(line_sha, str) or not line_sha.strip():
        gaps.append(f"{label}:source_refs.official.line_sha256")
    if gaps:
        if missing_code == "missing_native_source_refs":
            raise Unproven(missing_code, gaps)
        raise Unproven(missing_code)
    need(
        HEX64.fullmatch(line_sha)
        and line_sha.strip("0")
        and (expected_sha is _UNSET or line_sha == expected_sha),
        hash_code,
    )
    need(
        path == path.strip()
        and not Path(path).is_absolute()
        and "\\" not in path
        and "\x00" not in path
        and ".." not in Path(path).parts,
        invalid_code,
    )

    if "reader" in official:
        need(official["reader"] == "daily_bars", invalid_code)
        digest = official.get("content_digest")
        if not isinstance(digest, str) or not digest.strip():
            if missing_code == "missing_native_source_refs":
                raise Unproven(missing_code, [f"{label}:source_refs.official.content_digest"])
            raise Unproven(missing_code)
        need(
            set(official.keys()) == {"reader", "path", "line", "line_sha256", "content_digest", "source_id"},
            invalid_code,
        )
        need(path == f"daily_bars/_manifest/date={day}.json", invalid_code)
        need(official["line"] is None and official["source_id"] is None, invalid_code)
        need(HEX64.fullmatch(digest) and digest.strip("0"), invalid_code)
        if official_available_at is not None:
            need(stamp_ts(official_available_at) == datetime.fromisoformat(f"{day}T14:30:00+08:00"), invalid_code)
        return "daily_bars", line_sha, digest, None

    # run_files reader (intraday_reconcile.py:548-549): write-date partition paths remain valid.
    need(set(official.keys()) <= {"path", "line", "line_sha256", "source_id"}, invalid_code)
    need(
        not path.startswith("daily_bars/")
        and "daily_bars/_manifest/" not in path
        and path.endswith(".jsonl"),
        invalid_code,
    )
    line_no = official.get("line")
    need(type(line_no) is int and line_no >= 1, invalid_code)
    sid = official.get("source_id")
    if sid is not None:
        need(isinstance(sid, str) and bool(sid.strip()) and sid == sid.strip(), invalid_code)
    return "run_files", line_sha, None, sid


def check_official_source_ref(rec, day, symbol, *, out_official_refs=None):
    """Verify the sidecar's official source ref (run_files or daily_bars) against official_row_hash and day."""
    label = f"reconciliation record {day}/{symbol}.json"
    refs = rec.get("source_refs") if isinstance(rec.get("source_refs"), dict) else {}
    official = refs.get("official") if isinstance(refs.get("official"), dict) else None
    stamp_ts = recovery_ts if rec.get("kind") == "readmitted" else ts
    reader, line_sha, _digest, sid = verify_official_ref(
        official,
        day,
        label,
        expected_sha=rec.get("official_row_hash"),
        official_available_at=rec.get("official_available_at"),
        stamp_ts=stamp_ts,
    )
    if out_official_refs is not None:
        out_official_refs.append((line_sha, ("official", native(symbol), day, reader, sid)))
    return refs


def check_source_refs(rec, entry, day, symbol, *, out_official_refs=None):
    """The reconciliation record's own official and minute source refs, each hash tied to its original."""
    label = f"reconciliation record {day}/{symbol}.json"
    refs = check_official_source_ref(rec, day, symbol, out_official_refs=out_official_refs)
    minute = refs.get("minute") if isinstance(refs.get("minute"), dict) else {}
    need("readmitted_rows_sha256" not in refs and "readmitted_rows_sha256" not in minute, "minute_source_hash_mismatch")
    need(set(minute.keys()) <= {"raw_response_hash", "shard_sha256", "content_hash", "row_count"},
         "minute_source_hash_mismatch")
    wanted = {"source_refs.minute.raw_response_hash": minute.get("raw_response_hash"),
              "source_refs.minute.shard_sha256": minute.get("shard_sha256"),
              "source_refs.minute.content_hash": minute.get("content_hash")}
    gaps = [f"{label}:{k}" for k, v in wanted.items() if not isinstance(v, str) or not v.strip()]
    if gaps:
        raise Unproven("missing_native_source_refs", gaps)
    need(minute["raw_response_hash"] == entry.get("raw_response_hash"), "minute_source_hash_mismatch")
    need(minute["shard_sha256"] == entry.get("shard_sha256") and minute["content_hash"] == entry.get("content_hash"),
         "minute_source_hash_mismatch")


def readmit_rows_path(store, symbol, day):
    return Path(store.root) / RECONCILED_DIR / day / f"{symbol}.readmitted.jsonl.gz"


def is_rejudged_record(rec):
    return (
        isinstance(rec, dict)
        and rec.get("kind") == "readmitted"
        and rec.get("resolution") == REJUDGE_RESOLUTION
    )


def is_rejudgement_failed_record(rec):
    return (
        isinstance(rec, dict)
        and rec.get("kind") == KIND_REJUDGEMENT_FAILED
        and rec.get("resolution") == REJUDGE_FAIL_RESOLUTION
    )


def readmitted_shape_and_sha(rec, day, symbol):
    """Return ``(readmitted_rows_sha256, shape)`` where shape is ``initial`` (Shape A), ``reconciled`` (Shape B), or ``rejudged``."""
    label = f"reconciliation record {day}/{symbol}.json"
    refs = rec.get("source_refs")
    need(isinstance(refs, dict), "minute_source_hash_mismatch")
    has_top_key = "readmitted_rows_sha256" in refs
    has_min_key = "minute" in refs
    if has_top_key and has_min_key:
        raise Unproven("minute_source_hash_mismatch")
    if not has_top_key and not has_min_key:
        raise Unproven("missing_native_source_refs", [f"{label}:source_refs.readmitted_rows_sha256"])
    if has_top_key:
        sha = refs.get("readmitted_rows_sha256")
        if sha in (None, ""):
            raise Unproven("missing_native_source_refs", [f"{label}:source_refs.readmitted_rows_sha256"])
        need(isinstance(sha, str) and HEX64.fullmatch(sha) and sha.strip("0") and sha == rec.get("shard_sha256"),
             "minute_source_hash_mismatch")
        need(set(refs.keys()) <= {"official", "volume_basis", "readmitted_rows_sha256", "quarantine_reason"},
             "minute_source_hash_mismatch")
        return sha, "initial"
    allowed_keys = (
        {"official", "official_rows", "official_rows_total", "official_rows_sha256",
         "volume_basis", "minute", "quarantine_reason", "quarantine_resolution"}
        if is_rejudged_record(rec)
        else {"official", "volume_basis", "minute"}
    )
    need(set(refs.keys()) <= allowed_keys, "minute_source_hash_mismatch")
    minute = refs.get("minute")
    need(isinstance(minute, dict), "minute_source_hash_mismatch")
    sha = minute.get("readmitted_rows_sha256")
    if sha in (None, ""):
        raise Unproven("missing_native_source_refs", [f"{label}:source_refs.minute.readmitted_rows_sha256"])
    need(isinstance(sha, str) and HEX64.fullmatch(sha) and sha.strip("0") and sha == rec.get("shard_sha256"),
         "minute_source_hash_mismatch")
    if minute.get("row_count") in (None, ""):
        raise Unproven("missing_native_source_refs", [f"{label}:source_refs.minute.row_count"])
    need(set(minute.keys()) == {"readmitted_rows_sha256", "row_count"}, "minute_source_hash_mismatch")
    need(type(minute["row_count"]) is int and minute["row_count"] > 0, "sidecar_row_count_mismatch")
    return sha, ("rejudged" if is_rejudged_record(rec) else "reconciled")


def readmitted_sha_of(rec, day, symbol):
    """Return the verified readmitted_rows_sha256 (Shape A top-level or Shape B minute sub-object)."""
    return readmitted_shape_and_sha(rec, day, symbol)[0]


def readmitted_rows(store, symbol, day):
    """Stored readmitted minute rows; missing, corrupt, waived, replay, or duplicate-bar rows fail closed."""
    label = f"normalized/tw_price_1m_reconciled/{day}/{symbol}.readmitted.jsonl.gz"
    rpath = readmit_rows_path(store, symbol, day)
    if not rpath.is_file():
        raise Unproven("missing_original", label)
    try:
        rows = read_gz_strict(rpath)
    except Unproven as exc:
        if exc.code == "duplicate_key":
            raise
        raise Unproven("unreadable_minute_shard", label) from exc
    except (OSError, EOFError, ValueError, IntradayStoreError) as exc:
        raise Unproven("unreadable_minute_shard", label) from exc
    need(rows, "no_reconciled_rows")
    seen_starts = set()
    for i, r in enumerate(rows):
        need(isinstance(r, dict) and not r.get("waived") and r.get("replication_eligible") is not False, "waived_not_evidence")
        no_replay_marks(r)
        for k in ("bar_start", "fetched_at"):
            if r.get(k) in (None, ""):
                raise Unproven("invalid_or_missing_time", f"{label}:row[{i}].{k}")
        need(r.get("symbol") == symbol and r.get("session_date") == day, "readmitted_row_identity_mismatch")
        need(r["bar_start"] not in seen_starts, "duplicate_bar_start_in_refetch")
        seen_starts.add(r["bar_start"])
        recovery_ts(r["bar_start"])
        if r.get("bar_end") not in (None, ""):
            recovery_ts(r["bar_end"])
        check_published(r, recovery_ts(r["fetched_at"]), parser=recovery_ts)
    return rows


def _prior_refetch_valid(ordered_rows, cfg):
    """Return True iff normalized prior refetch rows satisfy native readmit_after_refetch preconditions."""
    if not ordered_rows or len({r["bar_start"] for r in ordered_rows}) != len(ordered_rows):
        return False
    agg = aggregate_minutes(ordered_rows, cfg)
    return (
        not agg.get("malformed")
        and "open" in agg
        and not agg["outside_session"]
        and agg["bar_count"] == len(ordered_rows)
        and agg["coverage"] >= cfg.min_coverage
        and agg["longest_missing_run"] <= cfg.max_gap_minutes
    )


def check_readmitted_raw(store, code, day, stored, fetched, q_at, now, *, prior_floor=None):
    """Verify native refetch raw envelope(s) against the stored readmitted rows and quarantine timing."""
    store_root = Path(store.root).resolve()
    raw_dir = store.raw_path(code, day).parent.resolve()
    candidates = sorted(raw_dir.glob(f"{code}.raw.refetch-*.jsonl.gz")) if raw_dir.is_dir() else []
    if not candidates:
        raise Unproven("missing_native_raw_source", f"raw/tw_price_1m/{day}/{code}.raw.refetch-*.jsonl.gz")
    floor = kbar_publication_time(date.fromisoformat(day))
    cfg = load_config()
    stored_shard = {r.get("bar_start"): tuple(r.get(k) for k in BAR_CORE) for r in stored}
    prior_refetches = []
    post_quarantine = []
    for raw in candidates:
        raw_resolved = raw.resolve()
        need(raw_resolved.parent == raw_dir, "raw_source_identity")
        rel = raw_resolved.relative_to(store_root).as_posix()
        header, raw_rows = read_raw_envelope(raw, rel)
        no_replay_marks(header, *raw_rows)
        need(header.get("dataset") == FINMIND_KBAR_DATASET and header.get("symbol") == code
             and header.get("session_date") == day, "raw_source_identity")
        want_hash = header.get("response_content_hash")
        need(isinstance(want_hash, str) and want_hash and want_hash == _stable_hash({"rows": raw_rows})
             and type(header.get("raw_row_count")) is int and header.get("raw_row_count") == len(raw_rows),
             "raw_source_hash_mismatch")
        need(raw.name == f"{code}.raw.refetch-{want_hash[:16]}.jsonl.gz", "raw_source_identity")
        if header.get("fetched_at") in (None, ""):
            raise Unproven("invalid_or_missing_time", f"{rel}:_envelope.fetched_at")
        got = recovery_ts(header.get("fetched_at"))
        quota = header.get("quota_meta")
        if isinstance(quota, dict) and quota.get("fetched_at") not in (None, ""):
            need(recovery_ts(quota["fetched_at"]) == got, "raw_source_fetched_at_mismatch")
        raw_pub = check_envelope_published(header, got, parser=recovery_ts)
        need(got >= floor, "fetched_before_publication")
        need(now is None or got <= now, "not_yet_available_at_now")
        norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
            raw_rows, symbol=code, session_date=day, fetched_at=header["fetched_at"],
            provider_published_at=header.get("provider_published_at"))
        check_raw_norm_stats(header, norm)
        need(not norm.conflicting_duplicates and not norm.unsupported_session_minutes, "raw_source_not_normalizable")
        need(norm.kept_bars > 0, "raw_source_without_bars")
        expected = {}
        ordered_raw = []
        for record in norm.records:
            parsed = record.metadata["normalized_row"]
            ordered_raw.append(parsed)
            core = tuple(parsed.get(k) for k in BAR_CORE)
            need(expected.setdefault(parsed["bar_start"], core) == core, "raw_source_conflict")
        if got <= q_at:
            prior_refetches.append((got, ordered_raw))
        else:
            post_quarantine.append((got, raw_pub, expected))
    if not post_quarantine:
        raise Unproven("refetch_not_after_quarantine")
    need(len(post_quarantine) == 1, "readmit_quarantine_binding_mismatch")
    for prior_got, prior_ordered in prior_refetches:
        need(prior_floor is None or prior_got > prior_floor, "readmit_quarantine_binding_mismatch")
        need(_prior_refetch_valid(prior_ordered, cfg), "readmit_quarantine_binding_mismatch")
    got, raw_pub, expected = post_quarantine[0]
    need(got == fetched, "raw_source_fetched_at_mismatch")
    need(stored_shard == expected, "raw_source_shard_mismatch")
    for row in stored:
        check_row_source_stamps(row, ((got, raw_pub),), parser=recovery_ts)


def check_quarantine_originals(store, code, day, qrec, entry, q_at, q_label, now=None, *,
                               q_stored_at=None, rec_official_sha=None, rec_official_vals=None,
                               rec_official_available_at=None, rec_official_reader=None,
                               rec_official_source_id=_UNSET, out_official_refs=None):
    """Verify original quarantine references (raw envelope, shard, incoming refs, and detail content)."""
    store_root = Path(store.root).resolve()
    raw_dir = store.raw_path(code, day).parent.resolve()
    floor = kbar_publication_time(date.fromisoformat(day))
    write_at = q_at if q_stored_at is None else q_stored_at
    orig_raw_hash = entry.get("raw_response_hash")
    need(qrec.get("original_raw_response_hash") == orig_raw_hash, "readmit_quarantine_binding_mismatch")
    q_in_path = qrec.get("incoming_raw_path")
    q_in_hash = qrec.get("incoming_raw_response_hash")
    need(q_in_hash == entry.get("incoming_raw_response_hash"),
         "readmit_quarantine_binding_mismatch")
    q_in_refs = qrec.get("incoming_raw_refs")
    e_in_refs = entry.get("incoming_raw_refs")
    need(isinstance(q_in_refs, list) and isinstance(e_in_refs, list) and q_in_refs == e_in_refs,
         "readmit_quarantine_binding_mismatch")
    if q_in_path is not None or q_in_hash is not None or q_in_refs:
        if q_in_path is None:
            raise Unproven("missing_native_raw_source", f"raw/tw_price_1m/{day}/{code}.raw.jsonl.gz")
        need(isinstance(q_in_path, str) and bool(q_in_path.strip()) and q_in_path == q_in_path.strip(),
             "readmit_quarantine_binding_mismatch")
        need(isinstance(q_in_hash, str) and bool(q_in_hash.strip()) and q_in_hash == q_in_hash.strip(),
             "readmit_quarantine_binding_mismatch")
        need({"path": q_in_path, "response_hash": q_in_hash} in q_in_refs,
             "readmit_quarantine_binding_mismatch")

    def _verify_quarantine_raw(raw_path, rel, want_hash, upper_bound=q_at):
        if Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise Unproven("raw_source_identity")
        if not raw_path.is_file():
            raise Unproven("missing_native_raw_source", rel)
        need(raw_path.resolve().parent == raw_dir and raw_path.name.startswith(code + ".raw"), "raw_source_identity")
        header, raw_rows = read_raw_envelope(raw_path, rel)
        no_replay_marks(header, *raw_rows)
        need(header.get("dataset") == FINMIND_KBAR_DATASET and header.get("symbol") == code
             and header.get("session_date") == day, "raw_source_identity")
        need(header.get("response_content_hash") == want_hash == _stable_hash({"rows": raw_rows}),
             "raw_source_hash_mismatch")
        need(type(header.get("raw_row_count")) is int and header.get("raw_row_count") == len(raw_rows),
             "raw_source_hash_mismatch")
        if header.get("fetched_at") in (None, ""):
            raise Unproven("invalid_or_missing_time", f"{rel}:_envelope.fetched_at")
        got = recovery_ts(header.get("fetched_at"))
        quota = header.get("quota_meta")
        if isinstance(quota, dict) and quota.get("fetched_at") not in (None, ""):
            need(recovery_ts(quota["fetched_at"]) == got, "raw_source_fetched_at_mismatch")
        raw_pub = check_envelope_published(header, got, parser=recovery_ts)
        need(got >= floor, "fetched_before_publication")
        need(got <= upper_bound, "raw_source_fetched_at_mismatch")
        return header, raw_rows, got, raw_pub

    verified_raw = False
    source_raws = []
    if orig_raw_hash is not None:
        need(isinstance(orig_raw_hash, str) and bool(orig_raw_hash.strip()), "raw_source_hash_mismatch")
        orig_raw_rel = f"raw/tw_price_1m/{day}/{code}.raw.jsonl.gz"
        source_raws.append(("main", *_verify_quarantine_raw(store.raw_path(code, day), orig_raw_rel, orig_raw_hash)))
        if raw_dir.is_dir():
            for add_raw in sorted(raw_dir.glob(f"{code}.raw.add-*.jsonl.gz")):
                add_rel = add_raw.resolve().relative_to(store_root).as_posix()
                add_hdr, _ = read_raw_envelope(add_raw, add_rel)
                want_add_hash = add_hdr.get("response_content_hash")
                need(isinstance(want_add_hash, str) and bool(want_add_hash.strip()), "raw_source_hash_mismatch")
                need(add_raw.name == f"{code}.raw.add-{want_add_hash[:16]}.jsonl.gz", "raw_source_identity")
                source_raws.append(("add", *_verify_quarantine_raw(add_raw, add_rel, want_add_hash)))
        verified_raw = True

    expected_orig, supplied_orig = {}, {}
    for raw_kind, header, raw_rows, got, raw_pub in source_raws:
        norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
            raw_rows, symbol=code, session_date=day, fetched_at=header["fetched_at"],
            provider_published_at=header.get("provider_published_at"),
        )
        check_raw_norm_stats(header, norm)
        need(not norm.conflicting_duplicates and not norm.unsupported_session_minutes,
             "raw_source_not_normalizable")
        if raw_kind == "add":
            need(norm.kept_bars > 0, "raw_source_without_bars")
        for record in norm.records:
            parsed = record.metadata["normalized_row"]
            core = tuple(parsed.get(k) for k in BAR_CORE)
            need(expected_orig.setdefault(parsed["bar_start"], core) == core, "raw_source_conflict")
            supplied_orig.setdefault(parsed["bar_start"], set()).add((got, raw_pub))

    shard_bytes_sha = shard_content = shard_row_count = None
    ordered_q = shard_fetched_max = orig_by_start = None
    has_manifest_shard = entry.get("shard") is not None or entry.get("content_hash") is not None
    if expected_orig or has_manifest_shard:
        if orig_raw_hash is None:
            raise Unproven("missing_native_raw_source", f"raw/tw_price_1m/{day}/{code}.raw.jsonl.gz")
        need(bool(expected_orig), "raw_source_without_bars")
        shard_rel = f"normalized/tw_price_1m/{day}/{code}.jsonl.gz"
        shard_path = store.shard_path(code, day)
        if not shard_path.is_file():
            raise Unproven("missing_original", shard_rel)
        need(entry.get("shard") == f"{code}.jsonl.gz" and isinstance(entry.get("content_hash"), str)
             and HEX64.fullmatch(entry["content_hash"]) and entry["content_hash"].strip("0"),
             "readmit_quarantine_binding_mismatch")
        try:
            q_shard_rows = read_gz_strict(shard_path)
        except Unproven as exc:
            if exc.code == "duplicate_key":
                raise
            raise Unproven("unreadable_minute_shard", shard_rel) from exc
        except (OSError, EOFError, ValueError, IntradayStoreError) as exc:
            raise Unproven("unreadable_minute_shard", shard_rel) from exc
        need(q_shard_rows, "raw_source_shard_mismatch")
        no_replay_marks(*q_shard_rows)
        for i, r in enumerate(q_shard_rows):
            need(isinstance(r, dict) and not r.get("waived") and r.get("replication_eligible") is not False,
                 "waived_not_evidence")
            need(r.get("dataset", DATASET) == DATASET, "not_minute_data")
            for k in ("bar_start", "fetched_at"):
                if r.get(k) in (None, ""):
                    raise Unproven("invalid_or_missing_time", f"{shard_rel}:row[{i}].{k}")
            need(r.get("symbol") == code and r.get("session_date") == day,
                 "quarantine_shard_identity_mismatch")
            need(not any(isinstance(r.get(k), bool) for k in CONTENT_FIELDS),
                 "readmit_quarantine_binding_mismatch")
            need(r.get("reconciled_at") is None and r.get("bar_availability_ts") is None,
                 "readmit_quarantine_binding_mismatch")
            r_got = recovery_ts(r["fetched_at"])
            check_published(r, r_got, parser=recovery_ts)
            need(r_got >= floor, "fetched_before_publication")
            need(r_got <= q_at, "raw_source_fetched_at_mismatch")
        ordered_q = sorted(q_shard_rows, key=lambda r: r["bar_start"])
        shard_fetched_max = max(recovery_ts(r["fetched_at"]) for r in ordered_q)
        orig_by_start = {r["bar_start"]: r for r in ordered_q}
        shard_content = _sha256(_canonical([[r["bar_start"], *(r.get(k) for k in CONTENT_FIELDS)] for r in ordered_q]))
        shard_bytes_sha = _sha256(shard_path.read_bytes())
        shard_row_count = len(q_shard_rows)
        need(entry.get("row_count") == shard_row_count and entry.get("content_hash") == shard_content,
             "content_hash_not_original")
        shard = {r["bar_start"]: tuple(r.get(k) for k in BAR_CORE) for r in q_shard_rows}
        need(len(shard) == len(q_shard_rows) and shard == expected_orig, "raw_source_shard_mismatch")
        for row in q_shard_rows:
            check_row_source_stamps(row, supplied_orig[row["bar_start"]], parser=recovery_ts)
    else:
        need(entry.get("row_count") in (0, None), "readmit_quarantine_binding_mismatch")
        need(not store.shard_path(code, day).exists(), "readmit_quarantine_binding_mismatch")

    raw_main_rel = f"raw/tw_price_1m/{day}/{code}.raw.jsonl.gz"
    if orig_raw_hash is None:
        if not any(isinstance(ref, dict) and ref.get("path") == raw_main_rel for ref in q_in_refs):
            raise Unproven("missing_native_raw_source", raw_main_rel)
        need(isinstance(q_in_refs[0], dict) and q_in_refs[0].get("path") == raw_main_rel,
             "readmit_quarantine_binding_mismatch")
    verified_incoming_raws = {}
    for idx, ref in enumerate(q_in_refs):
        need(isinstance(ref, dict) and set(ref.keys()) == {"path", "response_hash"},
             "readmit_quarantine_binding_mismatch")
        rel = text(ref.get("path"), "raw_source_identity")
        want_h = ref.get("response_hash")
        need(isinstance(want_h, str) and bool(want_h.strip()) and want_h == want_h.strip(),
             "raw_source_hash_mismatch")
        ref_path = store_root / rel
        need(
            ref_path.name in (f"{code}.raw.jsonl.gz", f"{code}.raw.conflict-{want_h[:16]}.jsonl.gz"),
            "raw_source_identity",
        )
        need(rel not in verified_incoming_raws, "readmit_quarantine_binding_mismatch")
        ref_upper = q_at if (idx == 0 or rel == raw_main_rel) else write_at
        verified_incoming_raws[rel] = _verify_quarantine_raw(ref_path, rel, want_h, upper_bound=ref_upper)
        verified_raw = True

    if raw_dir.is_dir():
        for conflict_raw in sorted(raw_dir.glob(f"{code}.raw.conflict-*.jsonl.gz")):
            conflict_resolved = conflict_raw.resolve()
            need(conflict_resolved.parent == raw_dir, "raw_source_identity")
            conflict_rel = conflict_resolved.relative_to(store_root).as_posix()
            need(conflict_rel in verified_incoming_raws, "readmit_quarantine_binding_mismatch")

    if not verified_raw:
        raise Unproven("missing_native_raw_source", f"raw/tw_price_1m/{day}/{code}.raw.jsonl.gz")

    orig_fetched_floor = (
        shard_fetched_max
        if shard_fetched_max is not None
        else max(
            [got for _, _, _, got, _ in source_raws]
            + ([verified_incoming_raws[q_in_refs[0]["path"]][2]] if q_in_refs else []),
            default=None,
        )
    )

    reason = qrec["reason"]
    incoming_norms = {}
    for rel, (r_hdr, r_raw_rows, _r_got, _r_pub) in verified_incoming_raws.items():
        need(all(isinstance(row, dict) for row in r_raw_rows), "readmit_quarantine_binding_mismatch")
        r_norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
            r_raw_rows, symbol=code, session_date=day, fetched_at=r_hdr["fetched_at"],
            provider_published_at=r_hdr.get("provider_published_at"))
        check_raw_norm_stats(r_hdr, r_norm)
        need(_triggers_incoming_quarantine(r_norm, orig_by_start), "readmit_quarantine_binding_mismatch")
        incoming_norms[rel] = r_norm
    if reason in (
        "conflicting_duplicate_minute_bars",
        "unsupported_session_shape",
        "conflicting_duplicate_in_batch",
        "conflicting_content_for_existing_key",
    ):
        in_path = qrec.get("incoming_raw_path")
        if isinstance(in_path, str) and in_path in verified_incoming_raws and verified_incoming_raws[in_path][2] > q_at:
            need(
                any(
                    rel != in_path
                    and verified_incoming_raws[rel][2] <= q_at
                    and _triggers_incoming_quarantine(r_norm, orig_by_start, reason)
                    for rel, r_norm in incoming_norms.items()
                ),
                "readmit_quarantine_binding_mismatch",
            )
    detail = qrec.get("detail")
    need(isinstance(detail, dict), "readmit_quarantine_binding_mismatch")
    incoming_rows = qrec.get("incoming_rows")
    incoming_count = qrec.get("incoming_row_count")
    need(isinstance(incoming_rows, list) and type(incoming_count) is int and incoming_count == len(incoming_rows),
         "readmit_quarantine_binding_mismatch")
    incoming_upper = q_at if (
        qrec.get("incoming_raw_path") == raw_main_rel
        or (len(q_in_refs) == 1 and isinstance(q_in_refs[0], dict)
            and qrec.get("incoming_raw_path") == q_in_refs[0].get("path"))
    ) else write_at
    for row in incoming_rows:
        need(isinstance(row, dict) and not row.get("waived") and row.get("replication_eligible") is not False,
             "waived_not_evidence")
        need(row.get("dataset", DATASET) == DATASET, "not_minute_data")
        need(row.get("symbol") == code and row.get("session_date") == day,
             "quarantine_incoming_row_identity_mismatch")
        need(isinstance(row.get("bar_start"), str) and bool(row["bar_start"])
             and recovery_ts(row["bar_start"]).astimezone(TAIPEI_TZ).date().isoformat() == day,
             "quarantine_incoming_row_identity_mismatch")
        need(row.get("reconciled_at") is None and row.get("bar_availability_ts") is None,
             "readmit_quarantine_binding_mismatch")
        if row.get("fetched_at") not in (None, ""):
            r_got = recovery_ts(row["fetched_at"])
            check_published(row, r_got, parser=recovery_ts)
            need(r_got >= floor, "fetched_before_publication")
            need(r_got <= incoming_upper, "raw_source_fetched_at_mismatch")

    if "source_refs" in detail and detail["source_refs"] is not None:
        need(isinstance(detail["source_refs"], dict), "readmit_quarantine_binding_mismatch")
    detail_refs = detail.get("source_refs") if isinstance(detail.get("source_refs"), dict) else None
    if detail_refs is not None and "minute" in detail_refs and detail_refs["minute"] is not None:
        need(isinstance(detail_refs["minute"], dict), "readmit_quarantine_binding_mismatch")
    detail_minute = detail_refs.get("minute") if isinstance(detail_refs, dict) and isinstance(detail_refs.get("minute"), dict) else None

    prior_refetch_cache = None

    def _prior_refetches(cfg):
        nonlocal prior_refetch_cache
        if prior_refetch_cache is not None:
            return prior_refetch_cache
        prior_candidates = sorted(raw_dir.glob(f"{code}.raw.refetch-*.jsonl.gz")) if raw_dir.is_dir() else []
        out = []
        for prior_raw in prior_candidates:
            prior_resolved = prior_raw.resolve()
            need(prior_resolved.parent == raw_dir, "raw_source_identity")
            rel = prior_resolved.relative_to(store_root).as_posix()
            header, raw_rows = read_raw_envelope(prior_raw, rel)
            no_replay_marks(header, *raw_rows)
            need(header.get("dataset") == FINMIND_KBAR_DATASET and header.get("symbol") == code
                 and header.get("session_date") == day, "raw_source_identity")
            want_h = header.get("response_content_hash")
            need(isinstance(want_h, str) and want_h and want_h == _stable_hash({"rows": raw_rows})
                 and type(header.get("raw_row_count")) is int and header.get("raw_row_count") == len(raw_rows),
                 "raw_source_hash_mismatch")
            need(prior_raw.name == f"{code}.raw.refetch-{want_h[:16]}.jsonl.gz", "raw_source_identity")
            if header.get("fetched_at") in (None, ""):
                raise Unproven("invalid_or_missing_time", f"{rel}:_envelope.fetched_at")
            got = recovery_ts(header.get("fetched_at"))
            quota = header.get("quota_meta")
            if isinstance(quota, dict) and quota.get("fetched_at") not in (None, ""):
                need(recovery_ts(quota["fetched_at"]) == got, "raw_source_fetched_at_mismatch")
            check_envelope_published(header, got, parser=recovery_ts)
            need(got >= floor, "fetched_before_publication")
            if got > q_at:
                continue
            need(orig_fetched_floor is None or got > orig_fetched_floor, "readmit_quarantine_binding_mismatch")
            norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
                raw_rows, symbol=code, session_date=day, fetched_at=header["fetched_at"],
                provider_published_at=header.get("provider_published_at"))
            check_raw_norm_stats(header, norm)
            need(not norm.conflicting_duplicates and not norm.unsupported_session_minutes,
                 "raw_source_not_normalizable")
            need(norm.kept_bars > 0, "raw_source_without_bars")
            ordered_prior = sorted(
                [r.metadata["normalized_row"] for r in norm.records],
                key=lambda r: r["bar_start"],
            )
            need(_prior_refetch_valid(ordered_prior, cfg), "readmit_quarantine_binding_mismatch")
            prior_sha = _sha256(_gz_bytes(_canonical(r) for r in ordered_prior))
            out.append((ordered_prior, prior_sha, got))
        prior_refetch_cache = out
        return out

    def _latest_prior_refetch(cfg, checked_at):
        priors = _prior_refetches(cfg)
        if not priors:
            return None
        latest_got = max(got for _, _, got in priors)
        latest_matches = [(rows, sha, got) for rows, sha, got in priors if got == latest_got]
        need(len(latest_matches) == 1, "readmit_quarantine_binding_mismatch")
        latest_rows, latest_sha, latest_got = latest_matches[0]
        need(latest_got <= checked_at, "readmit_quarantine_binding_mismatch")
        need(shard_fetched_max is None or latest_got > shard_fetched_max,
             "readmit_quarantine_binding_mismatch")
        need(conflict_fetched_max is None or latest_got > conflict_fetched_max,
             "readmit_quarantine_binding_mismatch")
        return latest_rows, latest_sha, latest_got

    RECON_OUTCOMES = {
        "reconciliation_fail": "fail",
        "reconciliation_no_official_row": "no_official_row",
        "reconciliation_official_row_conflict": "official_row_conflict",
    }

    q_comp_by_sha = {}
    conflict_fetched_max = (
        max(got for _, _, got, _ in verified_incoming_raws.values())
        if verified_incoming_raws else None
    )
    if reason in RECON_OUTCOMES:
        need(incoming_count == 0 and not incoming_rows, "readmit_quarantine_binding_mismatch")
        need(detail.get("outcome") == RECON_OUTCOMES[reason], "readmit_quarantine_binding_mismatch")
        if detail.get("checked_at") in (None, ""):
            raise Unproven("invalid_or_missing_time", f"{q_label}:detail.checked_at")
        checked_at = recovery_ts(detail["checked_at"])
        need(checked_at > session_bounds(date.fromisoformat(day))[0], "quarantine_before_session")
        need(now is None or checked_at <= now, "quarantine_not_yet_recorded")
        need(checked_at <= q_at, "readmit_quarantine_binding_mismatch")
        cfg = load_config()
        need(detail.get("tolerances") == cfg.tolerances(), "readmit_quarantine_binding_mismatch")

        if reason == "reconciliation_fail":
            if detail_minute is None:
                raise Unproven("missing_native_source_refs", [f"{q_label}:detail.source_refs.minute"])
            ref_official = detail_refs.get("official")
            ref_reader, ref_off_sha, _ref_digest, ref_off_sid = verify_official_ref(
                ref_official,
                day,
                f"{q_label}:detail",
                missing_code="readmit_quarantine_binding_mismatch",
                hash_code="readmit_quarantine_binding_mismatch",
                invalid_code="readmit_quarantine_binding_mismatch",
            )
            if out_official_refs is not None:
                out_official_refs.append((ref_off_sha, ("official", code, day, ref_reader, ref_off_sid)))
            if ref_reader == "daily_bars":
                need(checked_at >= datetime.fromisoformat(f"{day}T14:30:00+08:00"), "readmit_quarantine_binding_mismatch")
            vb = detail_refs.get("volume_basis")
            need(isinstance(vb, dict) and vb.get("status") in ("ok", "unavailable"),
                 "readmit_quarantine_binding_mismatch")

            if "readmitted_rows_sha256" in detail_minute:
                if expected_orig:
                    if shard_bytes_sha is None:
                        raise Unproven("missing_original", f"normalized/tw_price_1m/{day}/{code}.jsonl.gz")
                else:
                    if not q_in_refs:
                        if orig_raw_hash is None:
                            raise Unproven("missing_native_raw_source", f"raw/tw_price_1m/{day}/{code}.raw.jsonl.gz")
                        raise Unproven("raw_source_without_bars")
                    need(shard_bytes_sha is None, "readmit_quarantine_binding_mismatch")
                need(set(detail_minute.keys()) <= {"readmitted_rows_sha256", "row_count"},
                     "readmit_quarantine_binding_mismatch")
                prev_sha = detail_minute.get("readmitted_rows_sha256")
                need(isinstance(prev_sha, str) and HEX64.fullmatch(prev_sha) and prev_sha.strip("0"),
                     "readmit_quarantine_binding_mismatch")
                prev_count = detail_minute.get("row_count")
                if prev_count in (None, ""):
                    raise Unproven("missing_native_source_refs", [f"{q_label}:detail.source_refs.minute.row_count"])
                need(type(prev_count) is int and prev_count > 0, "readmit_quarantine_binding_mismatch")
                latest_prior = _latest_prior_refetch(cfg, checked_at)
                need(latest_prior is not None, "readmit_quarantine_binding_mismatch")
                latest_rows, latest_sha, latest_got = latest_prior
                need(len(latest_rows) == prev_count and latest_sha == prev_sha,
                     "readmit_quarantine_binding_mismatch")
                evaluated_rows, evaluated_fetched_max = latest_rows, latest_got
            else:
                need(conflict_fetched_max is None, "readmit_quarantine_binding_mismatch")
                if not orig_raw_hash:
                    raise Unproven("missing_native_raw_source", f"raw/tw_price_1m/{day}/{code}.raw.jsonl.gz")
                if not expected_orig:
                    raise Unproven("raw_source_without_bars")
                if shard_bytes_sha is None:
                    raise Unproven("missing_original", f"normalized/tw_price_1m/{day}/{code}.jsonl.gz")
                need(not _prior_refetches(cfg), "readmit_quarantine_binding_mismatch")
                need(set(detail_minute.keys()) <= {"raw_response_hash", "shard_sha256", "content_hash", "row_count"},
                     "readmit_quarantine_binding_mismatch")
                gaps = [f"{q_label}:detail.source_refs.minute.{k}"
                        for k in ("raw_response_hash", "shard_sha256", "content_hash", "row_count")
                        if detail_minute.get(k) in (None, "")]
                if gaps:
                    raise Unproven("missing_native_source_refs", gaps)
                need(detail_minute["raw_response_hash"] == orig_raw_hash, "readmit_quarantine_binding_mismatch")
                need(detail_minute["shard_sha256"] == shard_bytes_sha, "readmit_quarantine_binding_mismatch")
                need(detail_minute["content_hash"] == shard_content, "readmit_quarantine_binding_mismatch")
                need(type(detail_minute["row_count"]) is int and detail_minute["row_count"] == shard_row_count,
                     "readmit_quarantine_binding_mismatch")
                evaluated_rows, evaluated_fetched_max = ordered_q, shard_fetched_max

            need(checked_at >= evaluated_fetched_max, "readmit_quarantine_binding_mismatch")
            expected_agg = aggregate_minutes(evaluated_rows, cfg)
            obs_keys = (*PRICE_FIELDS, "volume", "raw_volume", "bar_count", "coverage", "longest_missing_run")
            obs = detail.get("observed")
            need(isinstance(obs, dict) and set(obs.keys()) == set(obs_keys)
                 and all(not isinstance(obs.get(k), bool)
                         and obs.get(k) == json.loads(_canonical(_fmt(expected_agg.get(k))))
                         for k in obs_keys),
                 "readmit_quarantine_binding_mismatch")
            off = detail.get("official")
            need(isinstance(off, dict) and set(off.keys()) == {*PRICE_FIELDS, "volume"},
                 "readmit_quarantine_binding_mismatch")
            off_vals = {k: dec(off.get(k), "readmit_quarantine_binding_mismatch") for k in (*PRICE_FIELDS, "volume")}
            if rec_official_sha is not None and ref_off_sha == rec_official_sha:
                need(off_vals == rec_official_vals, "readmit_quarantine_binding_mismatch")
                need(
                    rec_official_available_at is None or rec_official_available_at <= checked_at,
                    "readmit_quarantine_binding_mismatch",
                )
                if rec_official_reader is not None:
                    need(ref_reader == rec_official_reader, "readmit_quarantine_binding_mismatch")
                if rec_official_source_id is not _UNSET:
                    need(ref_off_sid == rec_official_source_id, "readmit_quarantine_binding_mismatch")
            off_row = OfficialRow(code, day, *(off_vals[k] for k in (*PRICE_FIELDS, "volume")), None, {})
            need(vb.get("official_total_volume") in (None, "")
                 or dec(vb["official_total_volume"], "readmit_quarantine_binding_mismatch") == off_row.volume,
                 "readmit_quarantine_binding_mismatch")
            if vb["status"] == "ok":
                comp_vol = check_volume_basis(detail, checked_at, f"{q_label}:detail",
                                              require_native_ref=True, quarantine_detail=True,
                                              out_components=q_comp_by_sha,
                                              parser=recovery_ts, code=code, day=day,
                                              out_source_refs=out_official_refs)
                basis_eval = {"status": "ok", "volume": comp_vol, "basis": vb["basis"]}
            else:
                q_comp_by_sha.update(check_unavailable_volume_basis(
                    vb, off_row, cfg, checked_at, now=now, code=code, day=day,
                    out_source_refs=out_official_refs,
                ))
                basis_eval = {"status": "unavailable", "reason": vb["reason"], "volume": None,
                              "basis": vb["basis"]}
            expected_violations = json.loads(_canonical(evaluate_aggregate(expected_agg, off_row, cfg, basis_eval)))
            need(bool(expected_violations) and detail.get("violations") == expected_violations,
                 "readmit_quarantine_binding_mismatch")
            need(detail.get("reason") == ",".join(sorted({v["reason"] for v in expected_violations})),
                 "readmit_quarantine_binding_mismatch")

        else:  # reconciliation_no_official_row / reconciliation_official_row_conflict
            if expected_orig:
                if shard_bytes_sha is None:
                    raise Unproven("missing_original", f"normalized/tw_price_1m/{day}/{code}.jsonl.gz")
                need(checked_at >= shard_fetched_max, "readmit_quarantine_binding_mismatch")
                latest_prior = _latest_prior_refetch(cfg, checked_at)
                if conflict_fetched_max is not None:
                    need(latest_prior is not None, "readmit_quarantine_binding_mismatch")
            else:
                if not q_in_refs:
                    if orig_raw_hash is None:
                        raise Unproven("missing_native_raw_source", f"raw/tw_price_1m/{day}/{code}.raw.jsonl.gz")
                    raise Unproven("raw_source_without_bars")
                need(shard_bytes_sha is None, "readmit_quarantine_binding_mismatch")
                need(_latest_prior_refetch(cfg, checked_at) is not None, "readmit_quarantine_binding_mismatch")

            if reason == "reconciliation_no_official_row":
                need(detail_minute is None
                     and detail.get("reason") == "no_official_row_for_symbol_day"
                     and detail.get("violations") == []
                     and detail.get("observed") == {}
                     and detail.get("official") == {}
                     and detail.get("source_refs") in ({}, None),
                     "readmit_quarantine_binding_mismatch")
            else:  # reconciliation_official_row_conflict
                need(detail_minute is None
                     and detail.get("reason") == "conflicting_official_rows"
                     and detail.get("violations") == []
                     and detail.get("observed") == {},
                     "readmit_quarantine_binding_mismatch")
                off = detail.get("official")
                need(isinstance(off, dict) and set(off.keys()) == {"rows"}
                     and isinstance(off["rows"], list) and len(off["rows"]) >= 2,
                     "readmit_quarantine_binding_mismatch")
                parsed_rows = []
                for row_vals in off["rows"]:
                    need(isinstance(row_vals, list) and len(row_vals) == 5, "readmit_quarantine_binding_mismatch")
                    parsed_rows.append(tuple(dec(v, "readmit_quarantine_binding_mismatch") for v in row_vals))
                need(len(set(parsed_rows)) >= 2, "readmit_quarantine_binding_mismatch")
                need(isinstance(detail_refs, dict) and set(detail_refs.keys()) == {"official"}
                     and isinstance(detail_refs.get("official"), list)
                     and len(detail_refs["official"]) == len(off["rows"]),
                     "readmit_quarantine_binding_mismatch")
                seen_off_by_sha = {}
                conflict_readers = set()
                conflict_digests = set()
                for ref_item, parsed_row in zip(detail_refs["official"], parsed_rows):
                    item_reader, item_sha, item_digest, item_sid = verify_official_ref(
                        ref_item,
                        day,
                        f"{q_label}:detail",
                        missing_code="readmit_quarantine_binding_mismatch",
                        hash_code="readmit_quarantine_binding_mismatch",
                        invalid_code="readmit_quarantine_binding_mismatch",
                    )
                    if out_official_refs is not None:
                        out_official_refs.append((item_sha, ("official", code, day, item_reader, item_sid)))
                    conflict_readers.add(item_reader)
                    if item_reader == "daily_bars":
                        conflict_digests.add(item_digest)
                    prev_sig = seen_off_by_sha.setdefault(item_sha, (parsed_row, item_sid))
                    need(prev_sig == (parsed_row, item_sid), "readmit_quarantine_binding_mismatch")
                    if rec_official_sha is not None and item_sha == rec_official_sha:
                        need(parsed_row == tuple(rec_official_vals[k] for k in (*PRICE_FIELDS, "volume")),
                             "readmit_quarantine_binding_mismatch")
                        if rec_official_reader is not None:
                            need(item_reader == rec_official_reader, "readmit_quarantine_binding_mismatch")
                        if rec_official_source_id is not _UNSET:
                            need(item_sid == rec_official_source_id, "readmit_quarantine_binding_mismatch")
                need(len(conflict_readers) == 1, "readmit_quarantine_binding_mismatch")
                if conflict_readers == {"daily_bars"}:
                    need(len(conflict_digests) == 1, "readmit_quarantine_binding_mismatch")

    elif reason in ("conflicting_duplicate_minute_bars", "unsupported_session_shape"):
        need(detail_minute is None, "readmit_quarantine_binding_mismatch")
        in_path = qrec.get("incoming_raw_path")
        if not isinstance(in_path, str) or in_path not in verified_incoming_raws:
            raise Unproven("missing_native_raw_source", f"raw/tw_price_1m/{day}/{code}.raw.jsonl.gz")
        in_hdr, in_raw_rows, in_got, in_pub = verified_incoming_raws[in_path]
        norm = incoming_norms.get(in_path)
        if norm is None:
            norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
                in_raw_rows, symbol=code, session_date=day, fetched_at=in_hdr["fetched_at"],
                provider_published_at=in_hdr.get("provider_published_at"))
        need(set(detail.keys()) == {"conflicting_duplicates", "unsupported_session_minutes"}
             and detail["conflicting_duplicates"] == list(norm.conflicting_duplicates)
             and detail["unsupported_session_minutes"] == list(norm.unsupported_session_minutes),
             "readmit_quarantine_binding_mismatch")
        if reason == "conflicting_duplicate_minute_bars":
            need(bool(norm.conflicting_duplicates), "readmit_quarantine_binding_mismatch")
        else:
            need(not norm.conflicting_duplicates and bool(norm.unsupported_session_minutes),
                 "readmit_quarantine_binding_mismatch")
        expected_rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
        need(len(incoming_rows) == len(expected_rows), "readmit_quarantine_binding_mismatch")
        for actual, expected in zip(incoming_rows, expected_rows):
            need(tuple(actual.get(k) for k in BAR_CORE) == tuple(expected.get(k) for k in BAR_CORE),
                 "readmit_quarantine_binding_mismatch")
            need(actual.get("fetched_at") not in (None, "") and recovery_ts(actual["fetched_at"]) == in_got,
                 "raw_source_fetched_at_mismatch")
            actual_pub = check_published(actual, in_got, parser=recovery_ts)
            if in_pub is not None and actual_pub is not None:
                need(actual_pub == in_pub, "row_published_at_not_from_source")
            need(not any(isinstance(actual.get(k), bool) for k in CONTENT_FIELDS),
                 "readmit_quarantine_binding_mismatch")
            need(actual.get("reconciled_at") is None and actual.get("bar_availability_ts") is None,
                 "readmit_quarantine_binding_mismatch")

    elif reason in ("conflicting_duplicate_in_batch", "conflicting_content_for_existing_key"):
        need(detail_minute is None and bool(incoming_rows), "readmit_quarantine_binding_mismatch")
        in_path = qrec.get("incoming_raw_path")
        if not isinstance(in_path, str) or in_path not in verified_incoming_raws:
            raise Unproven("missing_native_raw_source", f"raw/tw_price_1m/{day}/{code}.raw.jsonl.gz")
        in_hdr, in_raw_rows, in_got, in_pub = verified_incoming_raws[in_path]
        need(qrec.get("incoming_raw_response_hash") == in_hdr.get("response_content_hash"),
             "readmit_quarantine_binding_mismatch")
        if reason == "conflicting_duplicate_in_batch":
            need(set(detail.keys()) == {"bar_start"}, "readmit_quarantine_binding_mismatch")
            bad_start = text(detail.get("bar_start"), "readmit_quarantine_binding_mismatch")
            seen_batch = {}
            first_conflict = None
            for r in incoming_rows:
                st = r["bar_start"]
                c = tuple(r.get(k) for k in CONTENT_FIELDS)
                if st in seen_batch and seen_batch[st] != c:
                    first_conflict = st
                    break
                seen_batch[st] = c
            need(first_conflict == bad_start, "readmit_quarantine_binding_mismatch")
            adapter = FinMindTaiwanKBarAdapter()
            expected_cores = []
            for raw_row in in_raw_rows:
                need(isinstance(raw_row, dict), "readmit_quarantine_binding_mismatch")
                single = adapter.normalize_kbar_payload(
                    [raw_row], symbol=code, session_date=day, fetched_at=in_hdr["fetched_at"],
                    provider_published_at=in_hdr.get("provider_published_at"))
                need(not single.unsupported_session_minutes, "readmit_quarantine_binding_mismatch")
                for r in single.records:
                    nr = r.metadata["normalized_row"]
                    expected_cores.append(tuple(nr.get(k) for k in BAR_CORE))
            need(len(incoming_rows) == len(expected_cores), "readmit_quarantine_binding_mismatch")
            actual_cores = []
            for actual in incoming_rows:
                need(not any(isinstance(actual.get(k), bool) for k in CONTENT_FIELDS),
                     "readmit_quarantine_binding_mismatch")
                need(actual.get("fetched_at") not in (None, "") and recovery_ts(actual["fetched_at"]) == in_got,
                     "raw_source_fetched_at_mismatch")
                actual_pub = check_published(actual, in_got, parser=recovery_ts)
                if in_pub is not None and actual_pub is not None:
                    need(actual_pub == in_pub, "row_published_at_not_from_source")
                need(actual.get("reconciled_at") is None and actual.get("bar_availability_ts") is None,
                     "readmit_quarantine_binding_mismatch")
                actual_cores.append(tuple(actual.get(k) for k in BAR_CORE))
            need(Counter(actual_cores) == Counter(expected_cores), "readmit_quarantine_binding_mismatch")
        else:
            if not orig_raw_hash:
                raise Unproven("missing_native_raw_source", f"raw/tw_price_1m/{day}/{code}.raw.jsonl.gz")
            if not expected_orig:
                raise Unproven("raw_source_without_bars")
            if shard_bytes_sha is None:
                raise Unproven("missing_original", f"normalized/tw_price_1m/{day}/{code}.jsonl.gz")
            need(set(detail.keys()) == {"bar_starts", "conflict_count"}, "readmit_quarantine_binding_mismatch")
            in_by_start = {}
            for r in incoming_rows:
                need(r["bar_start"] not in in_by_start, "readmit_quarantine_binding_mismatch")
                in_by_start[r["bar_start"]] = r
            conflicts = sorted(
                k for k, r in in_by_start.items()
                if k in orig_by_start
                and tuple(orig_by_start[k].get(f) for f in ("open", "high", "low", "close", "volume"))
                != tuple(r.get(f) for f in ("open", "high", "low", "close", "volume"))
            )
            need(bool(conflicts)
                 and detail["conflict_count"] == len(conflicts)
                 and detail["bar_starts"] == conflicts[:50],
                 "readmit_quarantine_binding_mismatch")
            norm = incoming_norms.get(in_path)
            if norm is None:
                norm = FinMindTaiwanKBarAdapter().normalize_kbar_payload(
                    in_raw_rows, symbol=code, session_date=day, fetched_at=in_hdr["fetched_at"],
                    provider_published_at=in_hdr.get("provider_published_at"))
            need(not norm.conflicting_duplicates and not norm.unsupported_session_minutes,
                 "readmit_quarantine_binding_mismatch")
            expected_by_start = {
                r.metadata["normalized_row"]["bar_start"]: r.metadata["normalized_row"]
                for r in norm.records
            }
            need(set(in_by_start.keys()) == set(expected_by_start.keys()), "readmit_quarantine_binding_mismatch")
            for bar_start, expected in expected_by_start.items():
                actual = in_by_start[bar_start]
                need(not any(isinstance(actual.get(k), bool) for k in CONTENT_FIELDS),
                     "readmit_quarantine_binding_mismatch")
                need(tuple(actual.get(k) for k in BAR_CORE) == tuple(expected.get(k) for k in BAR_CORE),
                     "readmit_quarantine_binding_mismatch")
                need(actual.get("fetched_at") not in (None, "") and recovery_ts(actual["fetched_at"]) == in_got,
                     "raw_source_fetched_at_mismatch")
                actual_pub = check_published(actual, in_got, parser=recovery_ts)
                if in_pub is not None and actual_pub is not None:
                    need(actual_pub == in_pub, "row_published_at_not_from_source")
                need(actual.get("reconciled_at") is None and actual.get("bar_availability_ts") is None,
                     "readmit_quarantine_binding_mismatch")
    else:
        raise Unproven("readmit_quarantine_binding_mismatch")
    return q_comp_by_sha, orig_fetched_floor


def rejudged_basis(vb):
    """The basis a one-time re-judgement used: the close capture, or components when it held odd lots."""
    if (isinstance(vb, dict) and vb.get("basis") == BASIS_OFFICIAL_MINUS_COMPONENTS
            and vb.get("closing_report_ref") is not None):
        return BASIS_OFFICIAL_MINUS_COMPONENTS
    return BASIS_CLOSING_REPORT


def check_rejudged_origin(store, code, day, rec, fetched, reconciled, now, *, out_official_refs=None):
    """Verify full recovery chain for a 2026-12-22 closing-report basis re-judged symbol-day."""
    label = f"reconciliation record {day}/{code}.json"
    need(not rec.get("withheld"), "reconciliation_withheld")
    absent = [
        f"{label}:{k}" for k in ("quarantine_quarantined_at", "quarantine_resolved_at", "quarantine_resolution_sha256")
        if rec.get(k) in (None, "")
    ]
    if absent:
        raise Unproven("missing_native_fields", absent)
    q_label = f"normalized/tw_price_1m_quarantine/{day}/{code}.json"
    qpath = store.quarantine_path(code, day)
    qrec = read_json(qpath, q_label)
    no_replay_marks(qrec)
    text(qrec.get("reason"), "quarantine_without_reason")
    need(qrec.get("schema_version") == QUARANTINE_SCHEMA, "quarantine_not_formal_record")
    need(qrec.get("session_date") == day and qrec.get("symbol") == code, "quarantine_identity_mismatch")
    need(qrec.get("waived") is not True, "waived_not_evidence")
    need(qrec.get("resolved_at") is None and qrec.get("resolution") is None, "readmit_quarantine_binding_mismatch")
    need(qrec.get("quarantined_at") == rec["quarantine_quarantined_at"], "readmit_quarantine_binding_mismatch")
    eligible, expected_old_basis = is_rejudgement_eligible(qrec)
    need(eligible, "readmit_resolution_mismatch")
    q_sha = _sha256(qpath.read_bytes())

    res_entry = rec.get("quarantine_resolution")
    need(isinstance(res_entry, dict), "readmit_quarantine_binding_mismatch")
    no_replay_marks(res_entry)
    if res_entry.get("waived") is True or (
        isinstance(res_entry.get("resolution"), str)
        and res_entry["resolution"].startswith("operator_waiver:")
    ):
        raise Unproven("waived_not_evidence")
    need(res_entry.get("schema_version") == QUARANTINE_RESOLUTION_SCHEMA, "readmit_quarantine_binding_mismatch")
    need(res_entry.get("symbol") == code and res_entry.get("session_date") == day, "quarantine_identity_mismatch")
    need(res_entry.get("waived") is False, "waived_not_evidence")
    need(res_entry.get("resolution") == REJUDGE_RESOLUTION, "readmit_resolution_mismatch")
    need(res_entry.get("quarantined_at") == qrec.get("quarantined_at"), "readmit_quarantine_binding_mismatch")
    need(res_entry.get("quarantine_sha256") == q_sha, "readmit_quarantine_binding_mismatch")
    need(res_entry.get("quarantine_reason") == qrec.get("reason"), "readmit_quarantine_binding_mismatch")
    need(res_entry.get("resolved_at") == rec["quarantine_resolved_at"], "readmit_quarantine_binding_mismatch")
    need(res_entry.get("shard_sha256") == rec.get("shard_sha256"), "readmit_quarantine_binding_mismatch")
    used_basis = rejudged_basis((rec.get("source_refs") or {}).get("volume_basis"))
    need(
        res_entry.get("basis_change") == {
            "from_basis": expected_old_basis,
            "to_basis": used_basis,
            "decision_date": OPERATOR_BASIS_DECISION_DATE,
        },
        "readmit_quarantine_binding_mismatch",
    )
    res_entry_sha = _sha256(_canonical(res_entry))
    need(res_entry_sha == rec.get("quarantine_resolution_sha256"), "readmit_quarantine_binding_mismatch")

    refs = check_official_source_ref(rec, day, code, out_official_refs=out_official_refs)
    rec_off_vals = official_values(rec, label)
    rec_off_sha = refs["official"]["line_sha256"]
    rec_off_reader = "daily_bars" if refs["official"].get("reader") == "daily_bars" else "run_files"
    rec_off_sid = refs["official"].get("source_id")
    rec_off_avail = recovery_ts(rec["official_available_at"])
    readmitted_sha, _ = readmitted_shape_and_sha(rec, day, code)
    need((refs.get("volume_basis") or {}).get("basis") == used_basis, "volume_basis_invalid")
    if refs.get("quarantine_reason") is not None:
        need(refs.get("quarantine_reason") == qrec["reason"], "readmit_quarantine_binding_mismatch")
    want_res_ref = {
        "path": f"{RECONCILED_DIR.as_posix()}/{day}/{code}.json",
        "sha256": res_entry_sha,
        "resolution": REJUDGE_RESOLUTION,
    }
    need(refs.get("quarantine_resolution") == want_res_ref, "readmit_quarantine_binding_mismatch")

    q_at, res_at = recovery_ts(qrec["quarantined_at"]), recovery_ts(res_entry["resolved_at"])
    need(q_at > session_bounds(date.fromisoformat(day))[0], "quarantine_before_session")
    need(fetched >= kbar_publication_time(date.fromisoformat(day)), "fetched_before_publication")
    need(fetched <= q_at <= res_at <= reconciled, "readmit_time_order")
    need(now is None or (q_at <= now and res_at <= now), "quarantine_not_yet_recorded")

    m_label = f"normalized/tw_price_1m/{day}"
    manifest = read_manifest_strict(store, day)
    need(manifest.get("dataset") == DATASET and manifest.get("session_date") == day, "manifest_not_minute_dataset")
    check_manifest_summary(manifest, m_label)
    entry = (manifest.get("symbols") or {}).get(code)
    if not isinstance(entry, dict):
        raise Unproven("missing_original", f"{m_label}/manifest.json:symbols.{code}")
    no_replay_marks(entry, {k: v for k, v in manifest.items() if k != "symbols"})
    need(entry.get("status") == STATUS_QUARANTINED and entry.get("reason") == qrec["reason"], "quarantine_not_in_manifest")
    need(not entry.get("waived") and entry.get("replication_eligible") is not False, "waived_not_evidence")
    if entry.get("stored_at") in (None, ""):
        raise Unproven("invalid_or_missing_time", f"{m_label}/manifest.json:symbols.{code}.stored_at")
    q_stored_at = recovery_ts(entry["stored_at"])
    need(now is None or q_stored_at <= now, "quarantine_not_yet_recorded")
    need(q_at <= q_stored_at <= res_at <= reconciled, "readmit_time_order")
    q_comp_by_sha, _ = check_quarantine_originals(
        store, code, day, qrec, entry, q_at, q_label, now=now,
        q_stored_at=q_stored_at, rec_official_sha=rec_off_sha, rec_official_vals=rec_off_vals,
        rec_official_available_at=rec_off_avail, rec_official_reader=rec_off_reader,
        rec_official_source_id=rec_off_sid, out_official_refs=out_official_refs,
    )

    shard_path = store.shard_path(code, day)
    if not shard_path.is_file():
        raise Unproven("missing_original", f"normalized/tw_price_1m/{day}/{code}.jsonl.gz")
    stored = read_gz_strict(shard_path)
    need(stored, "no_reconciled_rows")
    need(_sha256(shard_path.read_bytes()) == readmitted_sha == rec.get("shard_sha256") == res_entry.get("shard_sha256"),
         "content_hash_not_original")
    minute_ref = refs.get("minute") if isinstance(refs.get("minute"), dict) else {}
    need(type(rec.get("row_count")) is int and rec["row_count"] == len(stored) == entry.get("row_count")
         and minute_ref.get("row_count") in (None, len(stored)), "sidecar_row_count_mismatch")
    need(isinstance(rec.get("content_hash"), str) and HEX64.fullmatch(rec["content_hash"])
         and rec["content_hash"].strip("0") and rec["content_hash"] == entry.get("content_hash"),
         "minute_source_hash_mismatch")
    return stored, readmitted_sha, "rejudged", q_comp_by_sha


def check_readmitted_origin(store, code, day, rec, fetched, reconciled, now, *, out_official_refs=None):
    """Verify full recovery chain for a native refetch_reconciled_pass symbol-day."""
    label = f"reconciliation record {day}/{code}.json"
    need(not rec.get("withheld"), "reconciliation_withheld")
    absent = [f"{label}:{k}" for k in ("quarantine_quarantined_at", "quarantine_resolved_at")
              if rec.get(k) in (None, "")]
    if absent:
        raise Unproven("missing_native_fields", absent)
    q_label = f"normalized/tw_price_1m_quarantine/{day}/{code}.json"
    qrec = read_json(store.quarantine_path(code, day), q_label)
    no_replay_marks(qrec)
    text(qrec.get("reason"), "quarantine_without_reason")
    need(qrec.get("schema_version") == QUARANTINE_SCHEMA, "quarantine_not_formal_record")
    need(qrec.get("session_date") == day and qrec.get("symbol") == code, "quarantine_identity_mismatch")
    need(qrec.get("waived") is not True, "waived_not_evidence")
    need(qrec.get("quarantined_at") == rec["quarantine_quarantined_at"]
         and qrec.get("resolved_at") == rec["quarantine_resolved_at"], "readmit_quarantine_binding_mismatch")
    need(qrec.get("resolution") == READMIT_RESOLUTION, "readmit_resolution_mismatch")
    need(qrec.get("waived") is False, "waived_not_evidence")
    refs = check_official_source_ref(rec, day, code, out_official_refs=out_official_refs)
    rec_off_vals = official_values(rec, label)
    rec_off_sha = refs["official"]["line_sha256"]
    rec_off_reader = "daily_bars" if refs["official"].get("reader") == "daily_bars" else "run_files"
    rec_off_sid = refs["official"].get("source_id")
    rec_off_avail = recovery_ts(rec["official_available_at"])
    readmitted_sha, readmit_shape = readmitted_shape_and_sha(rec, day, code)
    if readmit_shape == "initial":
        need(refs.get("quarantine_reason") == qrec["reason"], "readmit_quarantine_binding_mismatch")
    elif refs.get("quarantine_reason") is not None:
        need(refs.get("quarantine_reason") == qrec["reason"], "readmit_quarantine_binding_mismatch")
    q_at, res_at = recovery_ts(qrec["quarantined_at"]), recovery_ts(qrec["resolved_at"])
    need(q_at > session_bounds(date.fromisoformat(day))[0], "quarantine_before_session")
    need(fetched > q_at, "refetch_not_after_quarantine")
    need(fetched >= kbar_publication_time(date.fromisoformat(day)), "fetched_before_publication")
    need(q_at <= res_at and fetched <= res_at, "readmit_time_order")
    if readmit_shape == "initial":
        need(reconciled <= res_at, "readmit_time_order")
    else:
        need(res_at <= reconciled, "readmit_time_order")
    need(now is None or (q_at <= now and res_at <= now), "quarantine_not_yet_recorded")

    m_label = f"normalized/tw_price_1m/{day}"
    manifest = read_manifest_strict(store, day)
    need(manifest.get("dataset") == DATASET and manifest.get("session_date") == day, "manifest_not_minute_dataset")
    check_manifest_summary(manifest, m_label)
    entry = (manifest.get("symbols") or {}).get(code)
    if not isinstance(entry, dict):
        raise Unproven("missing_original", f"{m_label}/manifest.json:symbols.{code}")
    no_replay_marks(entry, {k: v for k, v in manifest.items() if k != "symbols"})
    need(entry.get("status") == STATUS_QUARANTINED and entry.get("reason") == qrec["reason"], "quarantine_not_in_manifest")
    need(not entry.get("waived") and entry.get("replication_eligible") is not False, "waived_not_evidence")
    if entry.get("stored_at") in (None, ""):
        raise Unproven("invalid_or_missing_time", f"{m_label}/manifest.json:symbols.{code}.stored_at")
    q_stored_at = recovery_ts(entry["stored_at"])
    need(now is None or q_stored_at <= now, "quarantine_not_yet_recorded")
    if readmit_shape == "initial":
        need(q_at <= q_stored_at <= reconciled <= res_at, "readmit_time_order")
    else:
        need(q_at <= q_stored_at <= res_at <= reconciled, "readmit_time_order")
    q_comp_by_sha, orig_fetched_floor = check_quarantine_originals(
        store, code, day, qrec, entry, q_at, q_label, now=now,
        q_stored_at=q_stored_at, rec_official_sha=rec_off_sha, rec_official_vals=rec_off_vals,
        rec_official_available_at=rec_off_avail, rec_official_reader=rec_off_reader,
        rec_official_source_id=rec_off_sid, out_official_refs=out_official_refs,
    )

    stored = readmitted_rows(store, code, day)
    check_readmitted_raw(store, code, day, stored, fetched, q_at, now, prior_floor=orig_fetched_floor)
    minute_ref = refs.get("minute") if isinstance(refs.get("minute"), dict) else {}
    need(type(rec.get("row_count")) is int and rec["row_count"] == len(stored)
         and minute_ref.get("row_count") in (None, len(stored)), "sidecar_row_count_mismatch")
    need(isinstance(rec.get("content_hash"), str) and HEX64.fullmatch(rec["content_hash"])
         and rec["content_hash"].strip("0"), "minute_source_hash_mismatch")
    return stored, readmitted_sha, readmit_shape, q_comp_by_sha


def dec(value, code):
    try:
        out = Decimal(value) if isinstance(value, str) and value.strip() == value and value else None
    except InvalidOperation:
        out = None
    need(out is not None and out.is_finite(), code)
    return out


def official_values(rec, label):
    """The sidecar's own official row; any absent value is a named gap, never filled in."""
    official = rec.get("official")
    keys = (*PRICE_FIELDS, "volume")
    gaps = [f"{label}:official.{k}" for k in keys if not isinstance(official, dict) or official.get(k) in (None, "")]
    if gaps:
        raise Unproven("missing_native_fields", gaps)
    return {k: dec(official[k], "official_value_invalid") for k in keys}


def _has_existing_key_conflict(norm, orig_by_start):
    """True iff normalized raw rows legitimately trigger an existing-key conflict against ``orig_by_start``."""
    if not orig_by_start or norm.conflicting_duplicates or norm.unsupported_session_minutes:
        return False
    for record in norm.records:
        parsed = record.metadata["normalized_row"]
        bar_start = parsed["bar_start"]
        if bar_start in orig_by_start and (
            tuple(orig_by_start[bar_start].get(f) for f in CONTENT_FIELDS)
            != tuple(parsed.get(f) for f in CONTENT_FIELDS)
        ):
            return True
    return False


def _triggers_incoming_quarantine(norm, orig_by_start=None, expected_reason=None):
    """True iff normalized raw rows legitimately trigger an incoming-raw quarantine."""
    if expected_reason == "conflicting_duplicate_minute_bars":
        return bool(norm.conflicting_duplicates)
    if expected_reason == "unsupported_session_shape":
        return not norm.conflicting_duplicates and bool(norm.unsupported_session_minutes)
    if expected_reason == "conflicting_duplicate_in_batch":
        return bool(norm.conflicting_duplicates) and not norm.unsupported_session_minutes
    if expected_reason == "conflicting_content_for_existing_key":
        return _has_existing_key_conflict(norm, orig_by_start)
    return (
        bool(norm.conflicting_duplicates)
        or bool(norm.unsupported_session_minutes)
        or _has_existing_key_conflict(norm, orig_by_start)
    )


def _check_component_ref(comp, idx, label, *, require_native_ref=False, err_code=None):
    """Verify native ``volume_basis.components[*].ref`` provenance and hash."""
    ref = comp.get("ref")
    if ref is None:
        if err_code:
            raise Unproven(err_code)
        raise Unproven("missing_native_source_refs", [f"{label}:source_refs.volume_basis.components[{idx}].ref"])
    need(isinstance(ref, dict), err_code or "volume_basis_invalid")
    need(set(ref.keys()) <= {"path", "line", "line_sha256", "source_id"}, err_code or "volume_basis_invalid")
    line_sha = ref.get("line_sha256")
    if line_sha in (None, ""):
        if err_code:
            raise Unproven(err_code)
        raise Unproven("missing_native_source_refs",
                       [f"{label}:source_refs.volume_basis.components[{idx}].ref.line_sha256"])
    need(isinstance(line_sha, str) and bool(HEX64.fullmatch(line_sha)) and bool(line_sha.strip("0")),
         err_code or "volume_basis_invalid")
    path = ref.get("path")
    if require_native_ref:
        if path in (None, ""):
            if err_code:
                raise Unproven(err_code)
            raise Unproven("missing_native_source_refs",
                           [f"{label}:source_refs.volume_basis.components[{idx}].ref.path"])
        need(isinstance(path, str) and bool(path.strip()) and path == path.strip()
             and not Path(path).is_absolute() and "\\" not in path and "\x00" not in path
             and ".." not in Path(path).parts
             and not path.startswith("daily_bars/") and "daily_bars/_manifest/" not in path
             and path.endswith((".jsonl", ".jsonl.gz")),
             err_code or "volume_basis_invalid")
    elif path is not None:
        need(isinstance(path, str) and bool(path.strip()) and path == path.strip()
             and not Path(path).is_absolute() and "\\" not in path and "\x00" not in path
             and ".." not in Path(path).parts
             and not path.startswith("daily_bars/") and "daily_bars/_manifest/" not in path
             and path.endswith((".jsonl", ".jsonl.gz")),
             err_code or "volume_basis_invalid")
    if "line" in ref:
        need(type(ref["line"]) is int and ref["line"] >= 1, err_code or "volume_basis_invalid")
    sid = ref.get("source_id")
    if sid is not None:
        need(isinstance(sid, str) and bool(sid.strip()) and sid == sid.strip(), err_code or "volume_basis_invalid")
    return line_sha, sid


def _check_closing_report_ref(vb, label, *, day, err_code=None):
    """Verify native ``volume_basis.closing_report_ref`` provenance, venue, and close-capture lineage."""
    ref = vb.get("closing_report_ref")
    code = err_code or "volume_basis_invalid"
    if ref is None:
        if err_code:
            raise Unproven(err_code)
        raise Unproven("missing_native_source_refs", [f"{label}:source_refs.volume_basis.closing_report_ref"])
    need(isinstance(ref, dict), code)
    required = (
        "path",
        "line",
        "line_sha256",
        "collector_source_id",
        "exchange_endpoint",
        "bundle_sha256",
        "bundle_run_id",
    )
    need(set(ref.keys()) <= {*required, "source_id"}, code)
    gaps = [f"{label}:source_refs.volume_basis.closing_report_ref.{k}" for k in required if ref.get(k) in (None, "")]
    if gaps:
        if err_code:
            raise Unproven(err_code)
        raise Unproven("missing_native_source_refs", gaps)
    line_sha = ref["line_sha256"]
    bundle_sha = ref["bundle_sha256"]
    need(isinstance(line_sha, str) and bool(HEX64.fullmatch(line_sha)) and bool(line_sha.strip("0")), code)
    need(isinstance(bundle_sha, str) and bool(HEX64.fullmatch(bundle_sha)) and bool(bundle_sha.strip("0")), code)
    bundle_run_id = ref["bundle_run_id"]
    need(isinstance(day, str) and is_close_capture_bundle_run_id(bundle_run_id, day), "closing_report_not_close_capture")
    path = ref["path"]
    need(isinstance(path, str) and bool(path.strip()) and path == path.strip()
         and not Path(path).is_absolute() and "\\" not in path and "\x00" not in path
         and ".." not in Path(path).parts
         and not path.startswith("daily_bars/") and "daily_bars/_manifest/" not in path
         and (path.endswith(".jsonl") or path.endswith(".jsonl.gz")),
         code)
    need(type(ref["line"]) is int and ref["line"] >= 1, code)
    collector_sid = ref["collector_source_id"]
    endpoint = ref["exchange_endpoint"]
    need(isinstance(collector_sid, str) and collector_sid in _COLLECTOR_SOURCE_MARKET, code)
    need(isinstance(endpoint, str), code)
    parsed = urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    need(parsed.scheme == "https" and host in _COLLECTOR_HOST_MARKET, code)
    src_market = _COLLECTOR_SOURCE_MARKET[collector_sid]
    need(src_market == _COLLECTOR_HOST_MARKET[host], code)
    sid = ref.get("source_id")
    if sid is not None:
        need(isinstance(sid, str) and bool(sid.strip()) and sid == sid.strip(), code)
    return line_sha, sid, src_market, bundle_run_id


def check_unavailable_volume_basis(vb, off_row, cfg, checked_at, now=None, *, code=None, day=None,
                                   out_source_refs=None):
    """Verify native ``intraday_reconcile.volume_basis`` ``status='unavailable'`` structure and reason."""
    if isinstance(vb, dict) and vb.get("basis") == BASIS_CLOSING_REPORT:
        need(
            set(vb.keys()) == {
                "basis", "official_total_volume", "closing_report_provisional",
                "closing_report_official", "components", "status", "reason",
            },
            "readmit_quarantine_binding_mismatch",
        )
        need(
            vb.get("status") == "unavailable"
            and vb.get("closing_report_provisional") is True
            and vb.get("closing_report_official") is False
            and vb.get("components") == [],
            "readmit_quarantine_binding_mismatch",
        )
        need(dec(vb.get("official_total_volume"), "readmit_quarantine_binding_mismatch") == off_row.volume,
             "readmit_quarantine_binding_mismatch")
        need(vb.get("reason") in CLOSING_REPORT_UNAVAILABLE_REASONS, "readmit_quarantine_binding_mismatch")
        return {}
    need(isinstance(vb, dict)
         and set(vb.keys()) == {"official_total_volume", "components", "basis", "status", "reason"},
         "readmit_quarantine_binding_mismatch")
    need(vb.get("status") == "unavailable" and vb.get("basis") == "official_total",
         "readmit_quarantine_binding_mismatch")
    need(dec(vb.get("official_total_volume"), "readmit_quarantine_binding_mismatch") == off_row.volume,
         "readmit_quarantine_binding_mismatch")
    need_cats = set(cfg.volume_component_categories)
    allowed_reasons = {
        "component_stock_or_date_mismatch",
        "component_market_unbound_or_mismatch",
        "component_unit_or_amount_unsupported",
        "component_negative",
        "component_category_unsupported",
        "component_category_duplicate",
        "component_availability_unknown",
        "components_exceed_official_total",
        *(f"component_category_missing:{k}" for k in need_cats),
    }
    raw_reason = text(vb.get("reason"), "readmit_quarantine_binding_mismatch")
    reason_tokens = raw_reason.split(",")
    need(all(tok and tok == tok.strip() and tok in allowed_reasons for tok in reason_tokens)
         and reason_tokens == sorted(set(reason_tokens)),
         "readmit_quarantine_binding_mismatch")
    reason_set = set(reason_tokens)
    comps = vb.get("components")
    need(isinstance(comps, list) and len(comps) > 0, "readmit_quarantine_binding_mismatch")

    observed_problems = set()
    seen_cats = set()
    markets = set()
    shares_list = []
    avail_times = []
    comp_by_sha = {}
    for idx, c in enumerate(comps):
        need(isinstance(c, dict)
             and set(c.keys()) == {"category", "shares", "unit", "market", "ref", "available_at"},
             "readmit_quarantine_binding_mismatch")
        need(isinstance(c["ref"], dict) and isinstance(c["category"], str) and isinstance(c["unit"], str)
             and (c["market"] is None or isinstance(c["market"], str)),
             "readmit_quarantine_binding_mismatch")
        line_sha, sid = _check_component_ref(c, idx, "", require_native_ref=True,
                                             err_code="readmit_quarantine_binding_mismatch")
        markets.add(c["market"])
        if c["shares"] is None:
            sh = None
            observed_problems.add("component_unit_or_amount_unsupported")
        else:
            need(c["unit"] in ("shares", "lots"), "readmit_quarantine_binding_mismatch")
            sh = dec(c["shares"], "readmit_quarantine_binding_mismatch")
            shares_list.append(sh)
            if sh < 0:
                observed_problems.add("component_negative")
        cat = c["category"]
        if cat not in need_cats:
            observed_problems.add("component_category_unsupported")
        elif cat in seen_cats:
            observed_problems.add("component_category_duplicate")
        seen_cats.add(cat)
        avail = c["available_at"]
        if avail is None:
            avail_t = None
            avail_times.append(None)
        else:
            text(avail, "readmit_quarantine_binding_mismatch")
            avail_t = recovery_ts(avail)
            need(avail_t <= checked_at and (now is None or avail_t <= now),
                 "readmit_quarantine_binding_mismatch")
            avail_times.append(avail_t)
        sig = (cat, sh, c["unit"], c["market"], avail_t, sid)
        need(comp_by_sha.setdefault(line_sha, sig) == sig, "readmit_quarantine_binding_mismatch")
        if out_source_refs is not None:
            if cat == "" and sh is None and c["unit"] == "" and c["market"] is None and avail_t is None:
                out_source_refs.append((line_sha, ("unattributable_volume_component", sid)))
            else:
                out_source_refs.append(
                    (line_sha, ("volume_component", code, day, cat, sh, c["unit"], c["market"], avail_t, sid))
                )

    for missing_cat in sorted(need_cats - seen_cats):
        observed_problems.add(f"component_category_missing:{missing_cat}")
    if None in markets or len(markets) > 1 or any(m not in ("TWSE", "TPEX") for m in markets):
        observed_problems.add("component_market_unbound_or_mismatch")

    if "components_exceed_official_total" in reason_set:
        need(reason_set == {"components_exceed_official_total"} and not observed_problems
             and all(t is not None and t <= checked_at for t in avail_times)
             and sum(shares_list, Decimal(0)) > off_row.volume,
             "readmit_quarantine_binding_mismatch")
    elif "component_availability_unknown" in reason_set:
        need(reason_set == {"component_availability_unknown"} and not observed_problems
             and any(t is None for t in avail_times),
             "readmit_quarantine_binding_mismatch")
    else:
        need(observed_problems <= reason_set
             and (reason_set - observed_problems) <= {
                 "component_market_unbound_or_mismatch",
                 "component_stock_or_date_mismatch",
             },
             "readmit_quarantine_binding_mismatch")
    return comp_by_sha


def _check_closing_evidence(basis, label, reconciled, *, parser, code, day):
    """Verify the close-capture evidence of a volume basis; return its volume and source claim."""
    need(basis.get("closing_report_provisional") is True and basis.get("closing_report_official") is False,
         "volume_basis_invalid")
    cr_vol = dec(basis.get("closing_report_volume"), "volume_basis_invalid")
    need(cr_vol >= 0, "volume_basis_invalid")
    if basis.get("closing_report_captured_at") in (None, ""):
        raise Unproven("invalid_or_missing_time", [f"{label}:source_refs.volume_basis.closing_report_captured_at"])
    cr_cap = parser(basis["closing_report_captured_at"])
    need(cr_cap.astimezone(TAIPEI_TZ).date().isoformat() == day, "closing_report_not_same_day")
    if basis.get("closing_report_available_at") in (None, ""):
        raise Unproven("invalid_or_missing_time", [f"{label}:source_refs.volume_basis.closing_report_available_at"])
    cr_avail = parser(basis["closing_report_available_at"])
    need(cr_cap <= cr_avail, "volume_basis_invalid")
    need(cr_avail <= reconciled, "component_after_reconciled")
    line_sha, sid, cr_market, cr_run_id = _check_closing_report_ref(basis, label, day=day)
    need(basis.get("closing_report_market") == cr_market, "component_market_unbound_or_mismatch")
    return cr_vol, (line_sha, ("closing_report", code, day, cr_market, cr_avail, cr_cap, sid, cr_run_id))


def check_volume_basis(rec, reconciled, label, *, require_native_ref=False, quarantine_detail=False,
                       peer_components=None, out_components=None, parser=ts,
                       code=None, day=None, out_source_refs=None):
    """Mirror intraday_reconcile.volume_basis: every configured category once, a bound market and unit,
    a non-negative amount, a known availability, and the comparable volume equal to total minus components."""
    refs = rec.get("source_refs") if isinstance(rec.get("source_refs"), dict) else {}
    if "volume_basis" not in refs:
        raise Unproven("missing_native_source_refs", [f"{label}:source_refs.volume_basis"])
    basis = refs["volume_basis"]
    need(isinstance(basis, dict), "volume_basis_invalid")
    if basis.get("basis") == BASIS_CLOSING_REPORT:
        need(basis.get("status") == "ok", "volume_basis_not_ok")
        total = official_values(rec, label)["volume"]
        comps = basis.get("components")
        need(isinstance(comps, list) and not comps and basis.get("component_available_at") in (None, ""),
             "volume_basis_invalid")
        need(dec(basis.get("official_total_volume"), "volume_basis_invalid") == total, "volume_basis_invalid")
        cr_vol, cr_claim = _check_closing_evidence(basis, label, reconciled, parser=parser, code=code, day=day)
        need(dec(basis.get("comparable_volume"), "volume_basis_invalid") == cr_vol, "volume_basis_invalid")
        # A quarantine detail may record the earlier mixed-basis failure; a pass never may.
        need(quarantine_detail or cr_vol % SHARES_PER_LOT == 0, "closing_report_volume_not_board_lots")
        if out_source_refs is not None:
            out_source_refs.append(cr_claim)
        return cr_vol
    if basis.get("component_available_at") not in (None, ""):
        need(parser(basis["component_available_at"]) <= reconciled, "component_after_reconciled")  # intraday_reconcile max()
    need(basis.get("status") == "ok", "volume_basis_not_ok")
    total = official_values(rec, label)["volume"]
    comps = basis.get("components")
    need(isinstance(comps, list), "volume_basis_invalid")
    need(basis.get("official_total_volume") in (None, "") or dec(basis["official_total_volume"], "volume_basis_invalid") == total,
         "volume_basis_invalid")
    # Component basis chosen because the close capture was not a whole number of board lots.
    odd_lot_close = any(str(k).startswith("closing_report_") for k in basis)
    cr_claim = None
    if odd_lot_close:
        need(comps and basis.get("basis") == BASIS_OFFICIAL_MINUS_COMPONENTS, "volume_basis_invalid")
        cr_vol, cr_claim = _check_closing_evidence(basis, label, reconciled, parser=parser, code=code, day=day)
        need(cr_vol % SHARES_PER_LOT != 0, "volume_basis_invalid")
    elif not quarantine_detail and day is not None:
        # From the effective date a pass states which close capture it was judged against.
        need(not load_config().uses_closing_report_basis(day), "closing_report_evidence_missing")
    if not comps:  # legal shape: no component evidence -> the official total itself
        need(basis.get("basis") == "official_total" and basis.get("component_available_at") in (None, ""),
             "volume_basis_invalid")
        return total
    need(basis.get("basis") == "official_total_minus_non_regular_categories", "volume_basis_invalid")
    gaps = [f"{label}:source_refs.volume_basis.components[{i}].available_at" for i, c in enumerate(comps)
            if not isinstance(c, dict) or c.get("available_at") in (None, "")]
    if basis.get("component_available_at") in (None, ""):
        gaps.append(f"{label}:source_refs.volume_basis.component_available_at")
    if gaps:
        raise Unproven("invalid_or_missing_time", gaps)
    categories = [c.get("category") for c in comps]
    wanted = set(load_config().volume_component_categories)
    absent = sorted(wanted - set(categories))
    if absent:
        raise Unproven("volume_component_category_missing",
                       [f"{label}:source_refs.volume_basis.components[category={k}]" for k in absent])
    need(len(categories) == len(set(categories)) and set(categories) == wanted, "volume_component_category_invalid")
    markets = {c.get("market") for c in comps}
    need(len(markets) == 1 and next(iter(markets)) in ("TWSE", "TPEX"), "component_market_unbound_or_mismatch")
    need(not odd_lot_close or markets == {basis["closing_report_market"]}, "component_market_unbound_or_mismatch")
    amount = Decimal(0)
    comp_entries = []
    for idx, c in enumerate(comps):
        line_sha, sid = _check_component_ref(c, idx, label,
                                             require_native_ref=require_native_ref or odd_lot_close)
        need(c.get("unit") in ("shares", "lots"), "component_unit_or_amount_unsupported")
        shares = dec(c.get("shares"), "component_unit_or_amount_unsupported")
        need(shares >= 0, "component_negative")
        amount += shares
        sig = (c["category"], shares, c["unit"], c["market"], parser(c["available_at"]), sid)
        has_path = isinstance(c.get("ref"), dict) and c["ref"].get("path") is not None
        comp_entries.append((line_sha, sig, has_path, sid))
    times = [parser(c["available_at"]) for c in comps]
    need(all(t <= reconciled for t in times), "component_after_reconciled")
    need(parser(basis["component_available_at"]) == max(times), "component_available_at_mismatch")
    comparable = total - amount
    need(comparable >= 0, "components_exceed_official_total")
    need(dec(basis.get("non_regular_total"), "volume_basis_invalid") == amount
         and dec(basis.get("comparable_volume"), "volume_basis_invalid") == comparable, "volume_basis_invalid")
    seen_by_sha = {}
    if require_native_ref:
        for line_sha, sig, _has_path, _sid in comp_entries:
            need(seen_by_sha.setdefault(line_sha, sig) == sig, "readmit_quarantine_binding_mismatch")
            if peer_components is not None and line_sha in peer_components:
                need(peer_components[line_sha] == sig, "readmit_quarantine_binding_mismatch")
        if out_components is not None:
            out_components.update(seen_by_sha)
    else:
        for line_sha, sig, has_path, sid in comp_entries:
            check_sig = sig if has_path else ("legacy", sid)
            need(seen_by_sha.setdefault(line_sha, check_sig) == check_sig, "volume_basis_invalid")
    if out_source_refs is not None:
        for line_sha, sig, has_path, sid in comp_entries:
            if require_native_ref or has_path:
                out_source_refs.append((line_sha, ("volume_component", code, day, *sig)))
            else:
                out_source_refs.append((line_sha, ("volume_component_legacy", code, day, sid)))
        if cr_claim is not None:
            out_source_refs.append(cr_claim)
    return comparable


def check_official_agreement(rec, agg, comparable, day, code):
    """The sidecar's own official row against the original minutes, by the formal tolerance (a contradiction is no pass)."""
    label = f"reconciliation record {day}/{code}.json"
    keys = (*PRICE_FIELDS, "volume")
    values = official_values(rec, label)
    row = OfficialRow(code, day, *(values[k] for k in keys), None, {})
    vb = (rec.get("source_refs") or {}).get("volume_basis") or {}
    if vb.get("basis") == BASIS_CLOSING_REPORT:
        basis = {"status": "ok", "volume": comparable, "basis": BASIS_CLOSING_REPORT}
    else:
        basis = {"status": "ok", "volume": comparable,
                 "basis": BASIS_OFFICIAL_TOTAL if comparable == values["volume"] else BASIS_OFFICIAL_MINUS_COMPONENTS}
    violations = evaluate_aggregate(agg, row, load_config(), basis)
    if violations:
        raise Unproven("official_minute_contradiction:" + ",".join(sorted({v["reason"] for v in violations})))


def check_original_minutes(store, code, day, rec, entry=None, *, readmitted_sha=None, readmit_shape=None, stored=None):
    """Hashes and the sidecar's observed aggregate are verified against the stored original minutes.

    Nothing is replaced by the recomputation: a stamp that differs from the original is a failure.
    """
    is_readmitted = rec.get("kind") == "readmitted"
    stored = stored if stored is not None else (readmitted_rows(store, code, day) if is_readmitted else shard_rows(store, code, day))
    ordered = sorted(stored, key=lambda r: r["bar_start"])
    content = _sha256(_canonical([[r["bar_start"], *(r.get(k) for k in CONTENT_FIELDS)] for r in ordered]))
    if is_readmitted:
        if readmit_shape is None:
            _, readmit_shape = readmitted_shape_and_sha(rec, day, code)
        rpath = store.shard_path(code, day) if is_rejudged_record(rec) else readmit_rows_path(store, code, day)
        need(rpath.is_file() and _sha256(rpath.read_bytes()) == rec.get("shard_sha256") == readmitted_sha
             and content == rec.get("content_hash"), "content_hash_not_original")
        agg = aggregate_minutes(ordered, load_config())
        want_keys = ((*PRICE_FIELDS, "volume", "bar_count") if readmit_shape == "initial"
                     else (*PRICE_FIELDS, "volume", "raw_volume", "bar_count", "coverage", "longest_missing_run"))
        got = rec.get("observed")
        need(isinstance(got, dict) and set(got.keys()) == set(want_keys)
             and all(not isinstance(got.get(k), bool)
                     and got.get(k) == json.loads(_canonical(_fmt(agg.get(k))))
                     for k in want_keys),
             "observed_not_original_minutes")
        return agg
    shard = store.shard_path(code, day)
    need(shard.is_file() and entry.get("content_hash") == content == rec.get("content_hash")
         == (rec["source_refs"]["minute"].get("content_hash"))
         and entry.get("shard_sha256") == _sha256(shard.read_bytes()) == rec.get("shard_sha256"),
         "content_hash_not_original")
    agg = aggregate_minutes(ordered, load_config())
    want = {k: _fmt(agg.get(k)) for k in (*PRICE_FIELDS, "volume", "raw_volume", "bar_count", "coverage",
                                        "longest_missing_run")}
    got = rec.get("observed")
    need(isinstance(got, dict) and set(got.keys()) == set(want.keys())
         and all(not isinstance(got.get(k), bool) and got.get(k) == json.loads(_canonical(v)) for k, v in want.items()),
         "observed_not_original_minutes")
    return agg


def day_rows(store, symbol, day, now=None, *, out_official_refs=None, official_conflicts=None):
    """Reconciled rows of one symbol-day, only with the sidecar original, its pass and times verified."""
    code = native(symbol)
    rec = read_original_record(store.root, day, code)
    no_replay_marks(rec)  # shared by D and D+1 and by the session count
    absent = [f"reconciliation record {day}/{code}.json:{k}" for k in ("waived", "replication_eligible") if k not in rec]
    if absent:  # intraday_reconcile._write_record always writes both; an absent flag is not an explicit non-waiver
        raise Unproven("missing_native_fields", absent)
    kind = rec.get("kind")
    need(rec.get("outcome") == "pass" and rec["waived"] is False and rec["replication_eligible"] is True
         and kind in ("reconciled", "readmitted"), "reconciliation_not_pass")
    need(not rec.get("withheld"), "reconciliation_withheld")
    cfg = load_config()
    label = f"reconciliation record {day}/{code}.json"
    cfg_gaps = [f"{label}:{k}" for k in ("config_hash", "tolerances") if rec.get(k) in (None, "", {})]
    if cfg_gaps:
        raise Unproven("missing_native_fields", cfg_gaps)
    need(rec["config_hash"] == cfg.config_hash and rec["tolerances"] == cfg.tolerances(),
         "reconciliation_config_mismatch")
    stamp_ts = recovery_ts if kind == "readmitted" else ts
    fetched, reconciled, available = (stamp_ts(rec[k]) for k in ("fetched_at", "reconciled_at", "bar_availability_ts"))
    q_comp_by_sha = None
    local_refs = []
    if kind == "readmitted":
        if is_rejudged_record(rec):
            stored, readmitted_sha, readmit_shape, q_comp_by_sha = check_rejudged_origin(
                store, code, day, rec, fetched, reconciled, now, out_official_refs=local_refs)
        else:
            stored, readmitted_sha, readmit_shape, q_comp_by_sha = check_readmitted_origin(
                store, code, day, rec, fetched, reconciled, now, out_official_refs=local_refs)
        agg = check_original_minutes(store, code, day, rec, readmitted_sha=readmitted_sha,
                                     readmit_shape=readmit_shape, stored=stored)
    else:
        entry = check_store_origin(store, code, day, fetched)
        check_source_refs(rec, entry, day, code, out_official_refs=local_refs)
        # sidecar's own count and hashes must be the original's: manifest entry and the rows actually stored
        stored = shard_rows(store, code, day)
        stored_count = len(stored)
        minute_ref = rec["source_refs"]["minute"]
        need(type(rec.get("row_count")) is int and rec["row_count"] == stored_count == entry.get("row_count")
             and minute_ref.get("row_count") in (None, stored_count), "sidecar_row_count_mismatch")
        need(isinstance(rec.get("content_hash"), str) and HEX64.fullmatch(rec["content_hash"]) and rec["content_hash"].strip("0")
             and rec["content_hash"] == entry.get("content_hash") and rec.get("shard_sha256") == entry.get("shard_sha256"),
             "minute_source_hash_mismatch")
        agg = check_original_minutes(store, code, day, rec, entry, stored=stored)
    if official_conflicts and (day, code) in official_conflicts:
        conflict_code = (
            official_conflicts[(day, code)]
            if isinstance(official_conflicts, dict)
            else "official_source_ref_conflict"
        )
        raise Unproven(conflict_code)
    need(fetched <= reconciled <= available, "record_time_order")
    need(now is None or available <= now, "not_yet_available_at_now")
    need(stamp_ts(rec["official_available_at"]) <= reconciled, "official_after_reconciled")
    comparable = check_volume_basis(
        rec, reconciled, f"reconciliation record {day}/{code}.json",
        require_native_ref=(kind == "readmitted"), peer_components=q_comp_by_sha, parser=stamp_ts,
        code=code, day=day, out_source_refs=local_refs,
    )
    seen_local = {}
    for line_sha, claim_sig in local_refs:
        prev_sig = seen_local.setdefault(line_sha, claim_sig)
        if prev_sig != claim_sig:
            if "official" in (prev_sig[0], claim_sig[0]):
                raise Unproven("official_source_ref_conflict")
            raise Unproven("readmit_quarantine_binding_mismatch" if kind == "readmitted" else "volume_basis_invalid")
    if out_official_refs is not None:
        out_official_refs.extend(local_refs)
    check_official_agreement(rec, agg, comparable, day, code)
    for row in stored:  # read_reconciled_rows overwrites both stamps: a non-empty original must agree
        if row.get("reconciled_at") not in (None, ""):
            need(stamp_ts(row["reconciled_at"]) == reconciled, "original_reconciled_at_conflict")
        if row.get("bar_availability_ts") not in (None, ""):
            ends = [stamp_ts(row[k]) for k in ("bar_end", "fetched_at") if row.get(k) not in (None, "")]
            need(stamp_ts(row["bar_availability_ts"]) == max(ends + [reconciled]), "original_availability_conflict")
    need(available > session_bounds(date.fromisoformat(day))[1], "record_availability_before_close")
    try:
        rows = read_reconciled_rows(store, code, day)
    except (OSError, EOFError, ValueError, IntradayStoreError) as exc:
        raise Unproven("unreadable_minute_shard", f"normalized/tw_price_1m/{day}/{code}:shard") from exc
    gaps = [f"normalized/tw_price_1m/{day}/{code}:reconciled_row[{i}].{k}" for i, r in enumerate(rows)
            for k in ("fetched_at", "reconciled_at", "bar_availability_ts", "bar_end") if r.get(k) in (None, "")]
    if gaps:
        raise Unproven("invalid_or_missing_time", gaps)
    no_replay_marks(*rows)
    check_row_times(rows, rec, parser=stamp_ts)
    need(max(stamp_ts(r["bar_availability_ts"]) for r in rows) == available, "record_availability_mismatch")
    need(max(stamp_ts(r.get("fetched_at")) for r in rows) == fetched, "row_fetched_at_mismatch")
    need(all(stamp_ts(r["reconciled_at"]) == reconciled for r in rows), "record_reconciled_mismatch")
    return rows


def check_sessions(store_root, now=None):
    store = IntradayStore(store_root)
    records = Path(store_root) / RECONCILED_DIR
    good, bad, missing, waived, seen, sidecars = {}, [], [], 0, set(), {}
    sidecar_official_claims = {}
    quarantine_official_claims = {}
    rejudge_failed_sidecars = {}
    matched_rejudge_failed = set()
    for path in sorted(records.glob("*/*.json")) if records.is_dir() else []:
        day, symbol = path.parent.name, path.stem
        try:
            need(date.fromisoformat(day).isoformat() == day, "noncanonical_date_dir")
            need(is_trading_day(day), "not_a_trading_day")
            rec = read_json(path, "reconciliation_record")
            key = (day, native(symbol))
            need(symbol == key[1], "record_identity_mismatch")
            need(key not in seen, "duplicate_symbol_day")
            seen.add(key)
            sidecars[key] = rec
            if rec.get("kind") == KIND_REJUDGEMENT_FAILED:
                no_replay_marks(rec)
                if rec.get("waived") is True:
                    raise Unproven("waived_not_evidence")
                need(rec.get("schema_version") == RECORD_SCHEMA, "readmit_quarantine_binding_mismatch")
                need(rec.get("symbol") == key[1] and rec.get("session_date") == day, "record_identity_mismatch")
                need(rec.get("waived") is False and rec.get("replication_eligible") is False, "waived_not_evidence")
                need(rec.get("resolution") == REJUDGE_FAIL_RESOLUTION, "quarantine_resolution_invalid")
                need(rec.get("outcome") in (OUTCOME_FAIL, OUTCOME_CONFLICT), "quarantine_resolution_invalid")
                need(rec.get("reconciled_at") is None and rec.get("bar_availability_ts") is None, "quarantine_resolution_invalid")
                rejudge_failed_sidecars[key] = symbol
                continue
            if rec.get("waived"):
                waived += 1
                continue
            day_off_refs = []
            day_rows(store, symbol, day, now, out_official_refs=day_off_refs)
            sidecar_official_claims[key] = (symbol, day_off_refs)
            good.setdefault(day, set()).add(key[1])
        except (Unproven, ValueError, OSError, EOFError, AttributeError, TypeError, IntradayStoreError) as exc:
            bad.append({"date": day, "symbol": symbol, "reason": getattr(exc, "code", type(exc).__name__)})
            missing.extend(as_list(getattr(exc, "missing", None)))
    quarantined, readmitted = [], []
    qdir = Path(store_root) / QUARANTINE_DIR
    for path in sorted(qdir.glob("*/*.json")) if qdir.is_dir() else []:
        day = path.parent.name
        try:
            rec = read_json(path, "quarantine_record")
            text(rec.get("reason"), "quarantine_without_reason")
            need(rec.get("schema_version") == QUARANTINE_SCHEMA, "quarantine_not_formal_record")
            no_replay_marks(rec)
            code = native(path.stem)
            need(path.stem == code, "quarantine_identity_mismatch")
            sidecar = Path(store_root) / RECONCILED_DIR / day / (code + ".json")
            sidecar_rec = read_json(sidecar, "reconciliation_record") if sidecar.is_file() else None
            paired_sidecar = sidecar_rec if sidecar_rec is not None else sidecars.get((day, code))
            res_val = rec.get("resolution")
            is_waived = bool(
                rec.get("waived")
                or (isinstance(res_val, str) and res_val.startswith("operator_waiver:"))
                or (paired_sidecar is not None and (paired_sidecar.get("waived") or paired_sidecar.get("kind") == "waived"))
            )
            if is_waived:
                need(res_val != READMIT_RESOLUTION, "waived_not_evidence")
                need(paired_sidecar is None or paired_sidecar.get("kind") != "readmitted", "waived_not_evidence")
                continue  # waived quarantines are not evidence (counted under waived_symbol_days elsewhere)
            q_at = recovery_ts(rec.get("quarantined_at"))
            need(q_at > session_bounds(date.fromisoformat(day))[0], "quarantine_before_session")
            need(rec.get("session_date") == day and rec.get("symbol") == code,
                 "quarantine_identity_mismatch")
            need(date.fromisoformat(day).isoformat() == day and is_trading_day(day), "quarantine_not_trading_day")
            need(now is None or q_at <= now, "quarantine_not_yet_recorded")
            manifest = read_manifest_strict(store, day)
            need(manifest.get("dataset") == DATASET and manifest.get("session_date") == day,
                 "manifest_not_minute_dataset")
            check_manifest_summary(manifest, f"normalized/tw_price_1m/{day}")  # same day summary as the clean path
            entry = (manifest.get("symbols") or {}).get(code)
            if not isinstance(entry, dict):
                raise Unproven("missing_original", f"normalized/tw_price_1m/{day}/manifest.json:symbols.{path.stem}")
            need(entry.get("status") == STATUS_QUARANTINED and entry.get("reason") == rec["reason"],
                 "quarantine_not_in_manifest")
            no_replay_marks(entry, {k: v for k, v in manifest.items() if k != "symbols"})
            if entry.get("waived"):
                need(res_val != READMIT_RESOLUTION, "waived_not_evidence")
                need(paired_sidecar is None or paired_sidecar.get("kind") != "readmitted", "waived_not_evidence")
                continue
            if rec.get("resolved_at") is not None or res_val is not None:
                need(res_val == READMIT_RESOLUTION, "quarantine_resolution_invalid")
                need(rec.get("waived") is False, "waived_not_evidence")
                if rec.get("resolved_at") in (None, ""):
                    raise Unproven("missing_native_fields", f"normalized/tw_price_1m_quarantine/{day}/{code}.json:resolved_at")
                res_at = recovery_ts(rec.get("resolved_at"))
                need(q_at <= res_at, "readmit_time_order")
                need(now is None or res_at <= now, "quarantine_not_yet_recorded")
                if sidecar_rec is None:
                    raise Unproven("missing_original", f"reconciliation record {day}/{code}.json")
                need(sidecar_rec.get("kind") == "readmitted", "readmit_sidecar_missing_or_invalid")
                need(code in good.get(day, ()), "readmit_evidence_invalid")
                readmitted.append({"date": day, "symbol": path.stem, "resolution": READMIT_RESOLUTION})
                continue
            validated_rejudge_fail = False
            if sidecar_rec is not None and is_rejudged_record(sidecar_rec):
                res_obj = sidecar_rec.get("quarantine_resolution")
                need(isinstance(res_obj, dict), "readmit_quarantine_binding_mismatch")
                no_replay_marks(res_obj)
                if res_obj.get("waived") is True or (
                    isinstance(res_obj.get("resolution"), str)
                    and res_obj["resolution"].startswith("operator_waiver:")
                ):
                    raise Unproven("waived_not_evidence")
                need(res_obj.get("waived") is False, "waived_not_evidence")
                need(res_obj.get("resolved_at") not in (None, ""), "missing_native_fields")
                res_at = recovery_ts(res_obj["resolved_at"])
                need(q_at <= res_at, "readmit_time_order")
                need(now is None or res_at <= now, "quarantine_not_yet_recorded")
                need(code in good.get(day, ()), "readmit_evidence_invalid")
                readmitted.append({"date": day, "symbol": path.stem, "resolution": REJUDGE_RESOLUTION})
                continue
            if sidecar_rec is not None and is_rejudgement_failed_record(sidecar_rec):
                res_obj = sidecar_rec.get("quarantine_resolution")
                need(isinstance(res_obj, dict), "readmit_quarantine_binding_mismatch")
                no_replay_marks(res_obj)
                if res_obj.get("waived") is True or (
                    isinstance(res_obj.get("resolution"), str)
                    and res_obj["resolution"].startswith("operator_waiver:")
                ):
                    raise Unproven("waived_not_evidence")
                eligible, expected_old_basis = is_rejudgement_eligible(rec)
                need(eligible, "readmit_resolution_mismatch")
                need(res_obj.get("schema_version") == QUARANTINE_RESOLUTION_SCHEMA, "readmit_quarantine_binding_mismatch")
                need(res_obj.get("symbol") == code and res_obj.get("session_date") == day, "quarantine_identity_mismatch")
                need(res_obj.get("waived") is False, "waived_not_evidence")
                need(res_obj.get("resolution") == REJUDGE_FAIL_RESOLUTION, "quarantine_resolution_invalid")
                need(res_obj.get("resolved_at") is None, "quarantine_resolution_invalid")
                need(res_obj.get("quarantined_at") == rec.get("quarantined_at") == sidecar_rec.get("quarantine_quarantined_at"),
                     "readmit_quarantine_binding_mismatch")
                need(res_obj.get("quarantine_reason") == rec.get("reason"), "readmit_quarantine_binding_mismatch")
                need(res_obj.get("quarantine_sha256") == _sha256(path.read_bytes()), "readmit_quarantine_binding_mismatch")
                rf_vb = (sidecar_rec.get("source_refs") or {}).get("volume_basis")
                need(
                    res_obj.get("basis_change") == {
                        "from_basis": expected_old_basis,
                        "to_basis": rejudged_basis(rf_vb),
                        "decision_date": OPERATOR_BASIS_DECISION_DATE,
                    },
                    "readmit_quarantine_binding_mismatch",
                )
                need(_sha256(_canonical(res_obj)) == sidecar_rec.get("quarantine_resolution_sha256"),
                     "readmit_quarantine_binding_mismatch")
                checked_at = recovery_ts(text(res_obj.get("checked_at"), "invalid_or_missing_time"))
                need(q_at <= checked_at and (now is None or checked_at <= now), "readmit_time_order")
                if rejudged_basis(rf_vb) == BASIS_OFFICIAL_MINUS_COMPONENTS:
                    check_volume_basis(sidecar_rec, checked_at, f"reconciliation record {day}/{code}.json",
                                       parser=recovery_ts, code=code, day=day)
                if isinstance(rf_vb, dict) and rf_vb.get("basis") == BASIS_CLOSING_REPORT and rf_vb.get("status") == "ok":
                    rf_lbl = f"reconciliation record {day}/{code}.json"
                    _check_closing_report_ref(rf_vb, rf_lbl, day=day, err_code="volume_basis_invalid")
                    rf_cap = recovery_ts(text(rf_vb.get("closing_report_captured_at"), "volume_basis_invalid"))
                    rf_avail = recovery_ts(text(rf_vb.get("closing_report_available_at"), "volume_basis_invalid"))
                    need(rf_cap.astimezone(TAIPEI_TZ).date().isoformat() == day, "closing_report_not_same_day")
                    need(rf_cap <= rf_avail, "volume_basis_invalid")
                need(code not in good.get(day, ()), "quarantined_day_counted")
                matched_rejudge_failed.add((day, code))
                validated_rejudge_fail = True
            need(code not in good.get(day, ()), "quarantined_day_counted")
            if paired_sidecar is not None and not validated_rejudge_fail:
                need(
                    paired_sidecar.get("kind") != "readmitted"
                    and paired_sidecar.get("quarantine_resolved_at") is None
                    and paired_sidecar.get("quarantine_quarantined_at") is None,
                    "readmit_quarantine_binding_mismatch",
                )
            if rec["reason"] in ("reconciliation_fail", "reconciliation_official_row_conflict"):
                q_detail = rec.get("detail")
                q_detail_refs = q_detail.get("source_refs") if isinstance(q_detail, dict) else None
                if isinstance(q_detail_refs, dict) and "official" in q_detail_refs:
                    q_lbl = f"normalized/tw_price_1m_quarantine/{day}/{code}.json:detail"
                    if rec["reason"] == "reconciliation_fail":
                        q_reader, q_sha, _q_digest, q_sid = verify_official_ref(
                            q_detail_refs["official"],
                            day,
                            q_lbl,
                            missing_code="official_source_ref_invalid",
                            hash_code="official_source_hash_mismatch",
                            invalid_code="official_source_ref_invalid",
                        )
                        q_claims = [(q_sha, ("official", code, day, q_reader, q_sid))]
                        q_vb = q_detail_refs.get("volume_basis")
                        if isinstance(q_vb, dict) and isinstance(q_vb.get("components"), list) and q_vb["components"]:
                            need(q_vb.get("status") in ("ok", "unavailable"), "volume_basis_invalid")
                            for idx, comp in enumerate(q_vb["components"]):
                                need(isinstance(comp, dict), "volume_basis_invalid")
                                c_sha, c_sid = _check_component_ref(
                                    comp, idx, q_lbl, require_native_ref=False, err_code="volume_basis_invalid",
                                )
                                cat = comp.get("category")
                                unit = comp.get("unit")
                                mkt = comp.get("market")
                                need(isinstance(cat, str) and isinstance(unit, str)
                                     and (mkt is None or isinstance(mkt, str)), "volume_basis_invalid")
                                raw_shares = comp.get("shares")
                                sh = None if raw_shares is None else dec(raw_shares, "volume_basis_invalid")
                                avail = comp.get("available_at")
                                avail_t = None if avail is None else recovery_ts(text(avail, "volume_basis_invalid"))
                                has_path = isinstance(comp.get("ref"), dict) and comp["ref"].get("path") is not None
                                if cat == "" and sh is None and unit == "" and mkt is None and avail_t is None:
                                    c_sig = ("unattributable_volume_component", c_sid)
                                elif has_path:
                                    c_sig = ("volume_component", code, day, cat, sh, unit, mkt, avail_t, c_sid)
                                else:
                                    c_sig = ("volume_component_legacy", code, day, c_sid)
                                q_claims.append((c_sha, c_sig))
                        if (isinstance(q_vb, dict) and q_vb.get("status") == "ok"
                                and (q_vb.get("basis") == BASIS_CLOSING_REPORT or "closing_report_ref" in q_vb)):
                            cr_sha, cr_sid, cr_mkt, cr_run_id = _check_closing_report_ref(q_vb, q_lbl, day=day, err_code="volume_basis_invalid")
                            cr_cap = recovery_ts(text(q_vb.get("closing_report_captured_at"), "volume_basis_invalid"))
                            cr_avail = recovery_ts(text(q_vb.get("closing_report_available_at"), "volume_basis_invalid"))
                            need(cr_cap.astimezone(TAIPEI_TZ).date().isoformat() == day, "closing_report_not_same_day")
                            need(cr_cap <= cr_avail, "volume_basis_invalid")
                            q_claims.append((cr_sha, ("closing_report", code, day, cr_mkt, cr_avail, cr_cap, cr_sid, cr_run_id)))
                        seen_q_local = {}
                        for c_sha, c_sig in q_claims:
                            prev_q_sig = seen_q_local.setdefault(c_sha, c_sig)
                            if prev_q_sig != c_sig:
                                if "official" in (prev_q_sig[0], c_sig[0]):
                                    raise Unproven("official_source_ref_conflict")
                                raise Unproven("volume_basis_invalid")
                        quarantine_official_claims[(day, code)] = (path.stem, q_claims)
                    else:
                        off_list = q_detail_refs["official"]
                        need(isinstance(off_list, list) and len(off_list) >= 2, "official_source_ref_invalid")
                        q_claims = []
                        seen_q_by_sha = {}
                        for item in off_list:
                            item_reader, item_sha, _item_digest, item_sid = verify_official_ref(
                                item,
                                day,
                                q_lbl,
                                missing_code="official_source_ref_invalid",
                                hash_code="official_source_hash_mismatch",
                                invalid_code="official_source_ref_invalid",
                            )
                            prev_q_sig = seen_q_by_sha.setdefault(item_sha, (item_reader, item_sid))
                            need(prev_q_sig == (item_reader, item_sid), "official_source_ref_conflict")
                            q_claims.append((item_sha, ("official", code, day, item_reader, item_sid)))
                        quarantine_official_claims[(day, code)] = (path.stem, q_claims)
            quarantined.append({"date": day, "symbol": path.stem, "reason": rec["reason"]})
        except (Unproven, OSError, ValueError, IntradayStoreError) as exc:
            bad.append({"date": day, "symbol": path.stem, "reason": getattr(exc, "code", "unreadable"),
                        "quarantine": True})
            missing.extend(as_list(getattr(exc, "missing", None)))
    for (day, code), sym_stem in sorted(rejudge_failed_sidecars.items()):
        if (day, code) not in matched_rejudge_failed:
            bad.append({"date": day, "symbol": sym_stem, "reason": "readmit_quarantine_binding_mismatch"})
    by_sha = {}
    for (day, code), (sym_stem, refs_list) in sidecar_official_claims.items():
        for line_sha, claim_sig in refs_list:
            by_sha.setdefault(line_sha, []).append((day, code, sym_stem, "sidecar", claim_sig))
    for (day, code), (q_stem, refs_list) in quarantine_official_claims.items():
        for line_sha, claim_sig in refs_list:
            by_sha.setdefault(line_sha, []).append((day, code, q_stem, "quarantine", claim_sig))
    conflict_sidecars = {}
    conflict_quarantines = {}
    for entries in by_sha.values():
        sigs = {claim_sig for _day, _code, _stem, _kind, claim_sig in entries}
        if len(sigs) > 1:
            conflict_reason = (
                "official_source_ref_conflict"
                if any(s[0] == "official" for s in sigs)
                else "volume_basis_source_ref_conflict"
            )
            for day, code, sym_stem, kind, _claim_sig in entries:
                target = conflict_sidecars if kind == "sidecar" else conflict_quarantines
                prev = target.get((day, code))
                if prev is None or conflict_reason == "official_source_ref_conflict":
                    target[(day, code)] = (sym_stem, conflict_reason)
    for (day, code), (sym_stem, conflict_reason) in sorted(conflict_sidecars.items()):
        if day in good:
            good[day].discard(code)
            if not good[day]:
                del good[day]
        bad.append({"date": day, "symbol": sym_stem, "reason": conflict_reason})
        remaining_readmitted = []
        for r in readmitted:
            if r["date"] == day and native(r["symbol"]) == code:
                bad.append({"date": day, "symbol": r["symbol"], "reason": "readmit_evidence_invalid", "quarantine": True})
            else:
                remaining_readmitted.append(r)
        readmitted = remaining_readmitted
    for (day, code), (q_stem, conflict_reason) in sorted(conflict_quarantines.items()):
        quarantined = [q for q in quarantined if not (q["date"] == day and native(q["symbol"]) == code)]
        bad.append({"date": day, "symbol": q_stem, "reason": conflict_reason, "quarantine": True})
    return {"sessions": sorted(good), "session_count": len(good), "symbol_days": sum(map(len, good.values())),
            "rejected_symbol_days": bad, "waived_symbol_days": waived, "quarantined": quarantined,
            "readmitted": readmitted, "missing_originals": missing}


# ------------------------------------------------------------------ next-session chain
def meta_of(record):
    return record.get("metadata") if isinstance(record.get("metadata"), dict) else {}


class InstrumentIdentity:
    """Accumulate exchange evidence without assigning the adapter's default venue to bare tickers."""

    def __init__(self, symbol):
        self.code, self.market = self.parse(symbol)

    @staticmethod
    def parse(symbol):
        try:
            code = native(symbol)
        except ValueError as exc:
            raise Unproven("invalid_equity_symbol") from exc
        need(code.isalnum(), "invalid_equity_symbol")
        # native() validates the suffix. TW alone is country-level evidence
        # under the intraday reconciliation contract.
        suffix = symbol.rpartition(".")[2].upper() if "." in symbol else None
        market = _normalize_market(suffix)
        need(suffix in (None, "TW") or market is not None, "invalid_equity_symbol")
        return code, market

    def add_market(self, market, reason="symbol_mismatch"):
        if market is not None:
            need(self.market in (None, market), reason)
            self.market = market

    def add_symbol(self, symbol, reason="symbol_mismatch"):
        code, market = self.parse(symbol)
        need(code == self.code, reason)
        self.add_market(market, reason)

    def check_layer(self, layer, reason="symbol_mismatch"):
        """Optional annotations may contradict a verified identity, never supply missing proof."""
        for key in ("symbol", "raw_symbol", "symbol_canonical"):
            if layer.get(key) is not None:
                code, market = self.parse(layer[key])
                need(code == self.code and market in (None, self.market), reason)
        for key in ("market", "venue", "exchange"):
            if layer.get(key) is not None:
                value = text(layer[key], reason)
                market = _normalize_market(value)
                need(value.upper() == "TW" or (market is not None and market == self.market), reason)

    def check_day(self, rec):
        # check_volume_basis has already verified every category, source and market.
        # ReconciliationResult.official_market is not persisted in the sidecar.
        vb = rec["source_refs"]["volume_basis"]
        if vb.get("basis") == BASIS_CLOSING_REPORT:
            self.add_market(vb["closing_report_market"])
            return
        for component in vb["components"]:
            self.add_market(component["market"])


def ids(key, *records):
    """Every value a layer carries for one identity field; two different values conflict."""
    values = [r.get(key) for rec in records for r in (rec, meta_of(rec)) if r.get(key) is not None]
    if not values:
        return None
    first = values[0]
    need(all(type(v) is type(first) and v == first for v in values[1:]), "identity_conflict")
    return first


def person(decision, label="decision.json"):
    tenant = text(decision.get("tenant_id"), "missing_tenant_id")
    need(ids("tenant_id", decision) in (None, tenant), "tenant_mismatch")
    persona, binding = ids("persona_id", decision), ids("persona_capital_binding_id", decision)
    absent = [f"{label}:metadata.{k}" for k, v in (("persona_id", persona), ("persona_capital_binding_id", binding))
              if v is None]
    if len(absent) == 2:
        raise Unproven("missing_persona_identity", absent)
    if persona is not None:
        text(persona, "missing_persona_identity")
    if binding is not None:
        text(binding, "missing_persona_identity")
    return tenant, persona or binding


def native_bar(bars, start):
    hit = [b for b in bars if ts(b["bar_start"]) == start]
    need(len(hit) == 1 and hit[0].get("partial") is not True, "bar_missing_or_partial")
    return hit[0]


def session_bars(rows, freq, symbol, day):
    try:
        return [b.to_dict() for b in aggregate_session(rows, freq, symbol=symbol, session_date=day)]
    except IntradayBarsError as exc:
        raise Unproven("bars_not_aggregable") from exc


def same_identity(record, tenant, persona_id, pcb, binding):
    """Identity a native record carries must not contradict the decision's, field by field; absent is not forced."""
    for src in (record, meta_of(record)):
        need(src.get("tenant_id") in (None, tenant), "identity_conflict")
        if src.get("persona_id") is not None:
            text(src.get("persona_id"), "identity_conflict")
            if persona_id is not None:
                need(src.get("persona_id") == persona_id, "identity_conflict")
        if src.get("persona_capital_binding_id") is not None:
            text(src.get("persona_capital_binding_id"), "identity_conflict")
            need(src.get("persona_capital_binding_id") == pcb, "identity_conflict")
        need(src.get("binding_id") in (None, binding), "identity_conflict")


def check_release_binding(settled, binding, tenant, decision, pending, chain, plan, graded_at):
    """A native binding replacement (paper_signal_producer retire path) must keep tenant and persona."""
    keys = ("retired_binding_id", "replacement_binding_id", "release_binding", "retired_at", "target_open_before_retirement")
    if not any(k in settled for k in keys):
        return None
    gaps = [f"{chain.name}/settlement.json:{k}" for k in keys if settled.get(k) in (None, "", {})]
    if gaps:
        raise Unproven("missing_native_fields", gaps)
    release = settled["release_binding"]
    # paper_signal_producer: a binding retired at or before the target open supersedes; only an earlier open may fill
    need(settled["target_open_before_retirement"] is True
         and ts(plan["execution_target_bar_start"]) < ts(settled["retired_at"]), "retired_before_target_open")
    need(isinstance(release, dict), "release_binding_conflict")
    retired_binding = text(settled["retired_binding_id"], "release_binding_conflict")
    current_binding = text(binding, "release_binding_conflict")
    replacement_binding = text(settled["replacement_binding_id"], "release_binding_conflict")
    release_binding_id = text(release.get("binding_id"), "release_binding_conflict")
    rel_meta_binding = meta_of(release).get("binding_id")
    if rel_meta_binding is not None:
        need(text(rel_meta_binding, "release_binding_conflict") == release_binding_id, "release_binding_conflict")
    need(retired_binding == current_binding and replacement_binding == release_binding_id != current_binding,
         "release_binding_conflict")
    carried = [f"{chain.name}/settlement.json:release_binding.{k}" for k in ("tenant_id", "persona_capital_binding_id")
               if release.get(k) in (None, "")]
    for label, rec in (("decision.json", decision),
                       ("pending.json:decision_out", pending["decision_out"]),
                       ("settlement.json:decision_out", settled["decision_out"])):
        if ids("persona_capital_binding_id", rec) in (None, ""):
            carried.append(f"{chain.name}/{label}:metadata.persona_capital_binding_id")
    if carried:
        raise Unproven("missing_native_fields", carried)
    not_replay(release)
    need(all(v == tenant for v in (release.get("tenant_id"), meta_of(release).get("tenant_id")) if v is not None),
         "release_binding_other_tenant")
    d_pcb = text(ids("persona_capital_binding_id", decision), "release_binding_other_persona")
    p_out_pcb = text(ids("persona_capital_binding_id", pending["decision_out"]), "release_binding_other_persona")
    s_out_pcb = text(ids("persona_capital_binding_id", settled["decision_out"]), "release_binding_other_persona")
    rel_top_pcb = text(release.get("persona_capital_binding_id"), "release_binding_other_persona")
    rel_meta_pcb = meta_of(release).get("persona_capital_binding_id")
    if rel_meta_pcb is not None:
        need(text(rel_meta_pcb, "release_binding_other_persona") == rel_top_pcb, "release_binding_other_persona")
    need(d_pcb == p_out_pcb == s_out_pcb == rel_top_pcb, "release_binding_other_persona")
    want_persona = ids("persona_id", decision, settled["decision_out"])
    have_persona = [v for v in (release.get("persona_id"), meta_of(release).get("persona_id")) if v is not None]
    for v in have_persona:
        text(v, "release_binding_other_persona")
    need(len(set(have_persona)) <= 1, "release_binding_other_persona")
    if want_persona is not None:
        need(all(v == want_persona for v in have_persona), "release_binding_other_persona")
    # _shared_successor: same runtime and pool as the retired binding, explicitly paper (never inferred)
    absent = [f"{chain.name}/settlement.json:release_binding.{k}" for k in ("runtime_id", "capital_pool_id", "deployment_mode")
              if release.get(k) in (None, "")]
    wanted = {k: ids(k, decision, settled["decision_out"]) for k in ("runtime_id", "capital_pool_id")}
    absent += [f"{chain.name}/decision.json:{k}" for k, v in wanted.items() if v in (None, "")]
    if absent:
        raise Unproven("missing_native_fields", absent)
    need(release["deployment_mode"] == "paper", "release_binding_not_paper")
    rel_rt = text(release["runtime_id"], "release_binding_other_runtime")
    want_rt = text(wanted["runtime_id"], "release_binding_other_runtime")
    if meta_of(release).get("runtime_id") is not None:
        need(text(meta_of(release)["runtime_id"], "release_binding_other_runtime") == rel_rt,
             "release_binding_other_runtime")
    need(rel_rt == want_rt, "release_binding_other_runtime")
    rel_pool = text(release["capital_pool_id"], "release_binding_other_capital_pool")
    want_pool = text(wanted["capital_pool_id"], "release_binding_other_capital_pool")
    if meta_of(release).get("capital_pool_id") is not None:
        need(text(meta_of(release)["capital_pool_id"], "release_binding_other_capital_pool") == rel_pool,
             "release_binding_other_capital_pool")
    need(rel_pool == want_pool, "release_binding_other_capital_pool")
    need(ts(settled["retired_at"]) <= graded_at, "retired_after_grading")  # a retirement cannot post-date the grade citing it
    rel_eff = None
    if "effective_at" in release:
        rel_eff = ts(text(release["effective_at"], "invalid_or_missing_time"))
        need(rel_eff <= graded_at, "release_binding_effective_after_grading")
    rel_meta = meta_of(release)
    if "effective_at" in rel_meta:
        meta_eff = ts(text(rel_meta["effective_at"], "invalid_or_missing_time"))
        need(meta_eff <= graded_at, "release_binding_effective_after_grading")
        if rel_eff is not None:
            need(meta_eff == rel_eff, "release_binding_conflict")
    return have_persona[0] if have_persona else None


def check_origin(chain, decision, pending, settled, plan, tenant, persona, did, instrument):
    """Native producer record: decision.json, both decision_out copies and the plan agree; nothing is filled in."""
    need(pending["binding_id"] == settled["binding_id"], "binding_id_mismatch")
    text(pending["binding_id"], "binding_id_mismatch")
    need(pending["settlement_mode"] == SETTLEMENT_MODE == settled["settlement_mode"], "not_delayed_simulated")
    need(pending["decision_out"] == settled["decision_out"], "decision_out_mismatch")
    need(pending["direction"] == settled["direction"], "direction_mismatch")
    out = pending["decision_out"]
    need(isinstance(out, dict) and isinstance(out.get("metadata"), dict), "decision_out_invalid")
    not_replay(out, settled["decision_out"])
    out_meta, dmeta = meta_of(out), meta_of(decision)
    need(out["decision_id"] == did, "decision_out_identity")
    instrument.add_symbol(out["symbol"], "decision_out_identity")
    for meta in (dmeta, out_meta):  # producer's raw_symbol is the original market-input symbol
        if meta.get("raw_symbol") is not None:
            instrument.add_symbol(meta["raw_symbol"], "decision_out_identity")
    need(out["tenant_id"] == tenant == out_meta["tenant_id"], "decision_out_tenant")
    # one strategy original: the producer's decision_id is hashed from these artifact fields, so all copies must carry one
    sd = settled["decision_out"]
    art = {k: ids(k, decision, out, sd) for k in ("artifact_registry_id", "artifact_id", "artifact_version", "artifact_checksum", "action", "strategy_id")}
    top = ("action", "strategy_id")  # producer stamps these at top level, the rest under metadata
    missing = [f"{chain.name}/{label}:{'' if k in top else 'metadata.'}{k}" for label, rec in
               (("decision.json", decision), ("pending.json:decision_out", out), ("settlement.json:decision_out", sd))
               for k in art if (rec.get(k) if k in top else meta_of(rec).get(k)) in (None, "")]
    if missing:
        raise Unproven("missing_native_fields", missing)
    need(all(isinstance(v, str) for v in art.values()), "artifact_identity_invalid")
    # producer loads the artifact with registry_id=artifact_id, so both must name the one registry record
    need(art["artifact_id"] == art["artifact_registry_id"], "artifact_identity_conflict")
    ids("source_worker", decision, out, settled["decision_out"])  # producer identity must not contradict across copies
    ids("market_input_snapshot_id", decision, out)  # the producer's one snapshot id: any two layers differing conflict
    keys = ("persona_id", "persona_capital_binding_id")
    for key in keys:
        vals = [v for rec in (decision, out) for v in (rec.get(key), meta_of(rec).get(key)) if v is not None]
        for v in vals:
            text(v, "decision_out_persona")
        need(len(set(vals)) <= 1, "decision_out_persona")
        if ids(key, out) is not None:
            text(ids(key, out), "decision_out_persona")
    for key in ("runtime_id", "signal_id", "capital_pool_id"):  # one native decision: no layer may carry another identity
        ids(key, decision, out, settled["decision_out"])
    if all(ids(k, out) is None for k in keys):
        raise Unproven("missing_persona_identity", [f"{chain.name}/pending.json:decision_out.metadata.{k}" for k in keys])
    # at least one same-named, non-empty identity field must be carried by both layers
    need(any(ids(k, out) and ids(k, out) == ids(k, decision) for k in keys), "decision_out_persona")
    bound = [v for v in (decision["binding_id"], dmeta.get("binding_id"), out["binding_id"], out_meta.get("binding_id"))
             if v is not None]
    need(all(v == pending["binding_id"] for v in bound), "decision_binding_mismatch")
    need(len({str(v).upper() for v in (decision["direction"], out["direction"], pending["direction"])}) == 1
         and str(decision["direction"]).upper() in ("LONG", "SHORT"), "decision_direction_mismatch")
    need({"BUY": "LONG", "SELL": "SHORT"}.get(art["action"].upper()) == str(decision["direction"]).upper(), "action_direction_conflict")
    need(ts(out["timestamp"]) == ts(decision["timestamp"]), "decision_out_time")
    decided, available = ts(plan["decision_time"]), ts(plan["bar_availability_ts"])
    for label, meta in (("decision", dmeta), ("decision_out", out_meta)):
        need(meta["market_input_bar_frequency"] == plan["bar_frequency"], "decision_frequency_conflict")
        need(ts(meta["bar_availability_ts"]) == available, "decision_out_availability")
        need(ts(meta["decision_time"]) == decided, "decision_out_time")
        need(ts(meta["market_input_observed_at"]) == available, "market_input_observed_conflict")  # producer takes both from observed_at
        for key, want in (("market_input_event_time", plan["bar_event_time"]),
                          ("execution_target_bar_start", plan["execution_target_bar_start"])):
            need(key not in meta or ts(meta[key]) == ts(want), "decision_out_" + key)
        if label == "decision_out":
            need(ts(meta.get("market_input_event_time")) == ts(plan["bar_event_time"]), "decision_out_market_input_event_time")
    need(ts(dmeta["market_input_observed_at"]) == ts(out_meta["market_input_observed_at"]), "market_input_observed_conflict")
    for top in (decision, out):
        if top.get("bar_availability_ts") is not None:
            need(ts(top["bar_availability_ts"]) == available, "decision_out_availability")


CONTENT_REF = re.compile(r"intraday-store://" + DATASET + r"/(\d{4}-\d{2}-\d{2})/([^/?#]+)\?sha256=([0-9a-f]{64})")


SNAPSHOT_ID = re.compile(r"mss-[0-9a-f]{24}")  # requirement_state.MarketSnapshot.snapshot_id
LINEAGE_KEYS = ("source_ids", "connector_ids", "content_refs", "ingest_run_ids")


def lineage_gaps(chain, decision, pending, settled):
    """Per-file native lineage gaps of all three producer copies, collected before any comparison."""
    gaps = []
    for label, rec in (("decision.json", decision), ("pending.json:decision_out", pending.get("decision_out")),
                       ("settlement.json:decision_out", settled.get("decision_out"))):
        if not isinstance(rec, dict):
            continue
        meta = meta_of(rec)
        data = meta.get("market_data") if isinstance(meta.get("market_data"), dict) else {}
        lineage = meta.get("market_input_lineage")
        pairs_ = (("market_input_snapshot_id", meta.get("market_input_snapshot_id")),
                  ("market_input_ref", meta.get("market_input_ref")),
                  ("market_data.source_ref", data.get("source_ref")), ("market_input_lineage", lineage))
        gaps += [f"{chain.name}/{label}:metadata.{k}" for k, v in pairs_ if v in (None, "", {}, [])]
        if isinstance(lineage, dict):
            gaps += [f"{chain.name}/{label}:metadata.market_input_lineage.{k}" for k in LINEAGE_KEYS
                     if lineage.get(k) in (None, "", [], {})]
    if gaps:
        raise Unproven("missing_native_fields", gaps)


def check_snapshot_origin(chain, store, decision, out, instrument, d_day, decided, available,
                          *, official_conflicts=None):
    """The producer's K4 snapshot stamps, each layer cross-checked against every symbol-day the snapshot cites."""
    code = instrument.code
    gaps, sources = [], {}
    for label, rec in (("decision.json", decision), ("pending.json:decision_out", out)):
        meta = meta_of(rec)
        data = meta.get("market_data") if isinstance(meta.get("market_data"), dict) else {}
        sources[label] = (meta.get("market_input_snapshot_id"), meta.get("market_input_ref"), data.get("source_ref"),
                          meta.get("market_input_lineage"))
        gaps += [f"{chain.name}/{label}:metadata.{k}" for k, v in zip(
            ("market_input_snapshot_id", "market_input_ref", "market_data.source_ref", "market_input_lineage"),
            sources[label]) if v in (None, "", {}, [])]
    lacking = [f"{chain.name}/{label}:metadata.market_input_lineage.{k}" for label, rec in
               (("decision.json", decision), ("pending.json:decision_out", out))
               for lineage in [meta_of(rec).get("market_input_lineage")] if isinstance(lineage, dict)
               for k in LINEAGE_KEYS if lineage.get(k) in (None, "", [], {})]
    if gaps or lacking:
        raise Unproven("missing_native_fields", gaps + lacking)
    shas = {}
    for (snapshot, ref, data_ref, lineage) in sources.values():
        need(isinstance(snapshot, str) and ref == data_ref == f"source-ingest://snapshots/{snapshot}",
             "snapshot_ref_conflict")
        need(SNAPSHOT_ID.fullmatch(snapshot) is not None, "snapshot_id_not_native")
        need(isinstance(lineage, dict) and lineage.get("source_ids") == [MINUTE_SOURCE_ID]
             and lineage.get("connector_ids") == [MINUTE_CONNECTOR_ID], "snapshot_lineage_not_minute")
        for k in LINEAGE_KEYS:
            need(isinstance(lineage[k], list) and all(isinstance(v, str) and v.strip() and v != "unknown"
                                                       for v in lineage[k]), "snapshot_lineage_invalid")
        need(isinstance(lineage.get("content_refs"), list) and lineage["content_refs"], "snapshot_lineage_invalid")
        got = {}
        for content in lineage["content_refs"]:
            hit = CONTENT_REF.fullmatch(content) if isinstance(content, str) else None
            need(hit is not None, "snapshot_content_ref_invalid")
            instrument.add_symbol(hit.group(2), "snapshot_lineage_other_symbol_or_day")
            need(hit.group(1) <= d_day, "snapshot_lineage_other_symbol_or_day")
            got[hit.group(1)] = hit.group(3)
        need(len(got) == len(lineage["content_refs"]) and d_day in got, "snapshot_lineage_other_symbol_or_day")
        # intraday_reconcile projects with the default run id of each cited day; any other run is unrelated
        need(set(lineage["ingest_run_ids"]) == {f"intraday-reconcile-{day}" for day in got}, "snapshot_lineage_run_mismatch")
        shas[json.dumps(sorted(lineage["content_refs"]))] = got
    need(len(shas) == 1 and len({sources[k][0] for k in sources}) == 1, "snapshot_ref_conflict")
    need(len({json.dumps(v[3], sort_keys=True) for v in sources.values()}) == 1, "snapshot_lineage_conflict")
    for day, sha in next(iter(shas.values())).items():
        need(is_trading_day(day), "snapshot_lineage_not_trading_day")
        # every cited day must itself be a real, passed, unwaived, non-replay reconciled day that was readable
        # at the decision time; the other 20 sessions can never stand in for it.
        rows = day_rows(store, code, day, decided, official_conflicts=official_conflicts)
        need(max(ts(r["bar_availability_ts"]) for r in rows) <= available, "snapshot_day_after_observation")
        rec = read_original_record(store.root, day, code)
        instrument.check_day(rec)
        if rec.get("kind") == "readmitted":
            expected_sha = readmitted_sha_of(rec, day, code)
            rpath = store.shard_path(code, day) if is_rejudged_record(rec) else readmit_rows_path(store, code, day)
            need(rpath.is_file() and _sha256(rpath.read_bytes()) == expected_sha == rec.get("shard_sha256") == sha,
                 "snapshot_lineage_shard_mismatch")
        else:
            minute = ((rec.get("source_refs") or {}).get("minute") or {})
            need(minute.get("shard_sha256") == sha, "snapshot_lineage_shard_mismatch")


PLAN_FIELDS = ('bar_frequency', 'horizon_bars', 'decision_day', 'target_day', 'decision_time', 'bar_event_time', 'bar_availability_ts', 'window_closes_at', 'execution_target_bar_start', 'expires_at')
OUT_FIELDS = ('decision_id', 'symbol', 'tenant_id', 'direction', 'binding_id', 'timestamp', 'metadata.tenant_id', 'metadata.decision_time', 'metadata.market_input_observed_at', 'metadata.market_input_bar_frequency', 'metadata.bar_availability_ts', 'metadata.market_input_event_time', 'metadata.market_input_bar', 'metadata.market_data.close', 'metadata.market_data.event_time')
PAPER_KEYS = ("source_worker", "environment", "metadata.is_real_order", "metadata.is_real_capital")
NATIVE_FIELDS = {
    "decision": PAPER_KEYS + ("decision_id", "symbol", "tenant_id", "timestamp", "direction", "binding_id",
                 "metadata.decision_time", "metadata.market_input_observed_at",
                 "metadata.market_input_bar_frequency", "metadata.bar_availability_ts",
                 "metadata.market_input_event_time", "metadata.market_input_bar",
                 "metadata.market_data.close", "metadata.market_data.event_time"),
    "pending": ("decision_id", "symbol", "binding_id", "direction", "status", "settlement_mode", "plan", "decision_out")
               + tuple("decision_out." + k for k in PAPER_KEYS) + tuple("plan." + k for k in PLAN_FIELDS) + tuple("decision_out." + k for k in OUT_FIELDS),
    "settlement": ("decision_id", "symbol", "binding_id", "direction", "status", "settlement_mode", "plan",
                   "decision_out", "fill.price", "fill.bar_start", "fill.price_observed_at",
                   "fill.settlement_mode") + tuple("decision_out." + k for k in PAPER_KEYS)
                  + tuple("plan." + k for k in PLAN_FIELDS) + tuple("decision_out." + k for k in OUT_FIELDS),
    "grade": ("decision_id", "status", "graded_at", "entry_open", "exit_close", "gross_return", "signed_return",
              "horizon_bar_start", "truncated", "price_observed_at", "settlement_mode", "bar_frequency", "horizon_bars"),
}


def dig(record, dotted):
    for part in dotted.split("."):
        record = record.get(part) if isinstance(record, dict) else None
    return record


def number(value):
    need(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value), "grade_value_invalid")
    return float(value)


def check_chain(chain, store, now, official_conflicts=None):
    names = ("decision", "pending", "settlement", "grade")
    docs, absent = {}, []
    for name in names:
        try:
            docs[name] = read_json(chain / (name + ".json"), f"{chain.name}/{name}.json", native_truncated=name == "grade")
        except Unproven as exc:
            if exc.code != "missing_original":
                raise
            absent.append(exc.missing)
    if absent:
        raise Unproven("missing_original", absent)
    decision, pending, settled, graded = (docs[n] for n in names)
    gaps = [f"{chain.name}/{n}.json:{k}" for n, keys in NATIVE_FIELDS.items() for k in keys
            if dig(docs[n], k) in (None, "", {})]
    if gaps:
        raise Unproven("missing_native_fields", gaps)
    tenant, persona = person(decision, f"{chain.name}/decision.json")
    graded_at = ts(graded.get("graded_at"))
    did, symbol = text(decision.get("decision_id"), "missing_decision_id"), text(decision.get("symbol"), "missing_symbol")
    instrument = InstrumentIdentity(symbol)
    code = instrument.code
    for record in (pending, settled, graded):
        need(record.get("decision_id") == did, "decision_id_mismatch")
    for record in (pending, settled):
        instrument.add_symbol(record["symbol"])
    if "symbol" in graded:
        need(graded["symbol"] is not None, "symbol_mismatch")
    not_replay(decision, pending, settled, graded)
    for rec in (decision, pending["decision_out"], settled["decision_out"]):
        need(isinstance(rec, dict), "decision_out_invalid")
        # paper_signal_producer stamps exactly these on every decision it emits (paper, never real order/capital)
        need(rec["source_worker"] == PAPER_PRODUCER and rec["environment"] == "paper"
             and rec["metadata"].get("is_real_order") is False and rec["metadata"].get("is_real_capital") is False,
             "not_paper_signal_producer_record")
    need(isinstance(settled.get("fill"), dict), "missing_fill")
    not_replay(settled["fill"])
    plan = pending.get("plan")
    need(isinstance(plan, dict), "missing_plan")
    if "fill" not in pending:  # pending_record writes fill=null explicitly: an absent key is a missing field
        raise Unproven("missing_native_fields", [f"{chain.name}/pending.json:fill"])
    need(pending.get("status") == STATUS_PENDING and "fill" in pending and pending["fill"] is None,
         "pending_original_not_pending")
    freq = plan.get("bar_frequency")
    need(freq in INTRADAY_FREQUENCIES, "not_intraday_frequency")
    frequency_minutes(freq)
    lineage_gaps(chain, decision, pending, settled)
    check_origin(chain, decision, pending, settled, plan, tenant, persona, did, instrument)
    embedded = decision.get("intraday_settlement")  # producer's own copy; never a substitute for pending.json
    if embedded is not None:
        need(isinstance(embedded, dict), "embedded_pending_invalid")
        no_replay_marks(embedded)
        if "fill" not in embedded:
            raise Unproven("missing_native_fields", [f"{chain.name}/decision.json:intraday_settlement.fill"])
        need(embedded.get("decision_id") == did, "embedded_pending_identity")
        instrument.add_symbol(embedded.get("symbol"), "embedded_pending_identity")
        need(str(embedded.get("direction")).upper() == str(pending["direction"]).upper(), "embedded_pending_direction")
        need(embedded.get("status") == STATUS_PENDING and embedded.get("settlement_mode") == SETTLEMENT_MODE
             and "fill" in embedded and embedded["fill"] is None, "embedded_pending_state")
        need(embedded.get("plan") == plan, "embedded_pending_plan")
    origin_persona_id = ids("persona_id", decision, pending["decision_out"], settled["decision_out"])
    origin_pcb = ids("persona_capital_binding_id", decision, pending["decision_out"], settled["decision_out"])
    for record in (pending, settled, graded, settled["fill"]):
        same_identity(record, tenant, origin_persona_id, origin_pcb, pending["binding_id"])
    need(settled["fill"].get("decision_id") in (None, did), "decision_id_mismatch")
    check_release_binding(settled, pending["binding_id"], tenant, decision, pending, chain, plan, graded_at)
    release_obj = settled.get("release_binding")
    release_binding_id = release_obj["binding_id"] if isinstance(release_obj, dict) else None
    chain_persona_id = ids(
        "persona_id", decision, pending["decision_out"], settled["decision_out"],
        pending, settled, graded, settled["fill"],
        *([release_obj] if isinstance(release_obj, dict) else ()),
    )
    chain_pcb = ids(
        "persona_capital_binding_id", decision, pending["decision_out"], settled["decision_out"],
        pending, settled, graded, settled["fill"],
        *([release_obj] if isinstance(release_obj, dict) else ()),
    )
    need(graded.get("bar_frequency") == freq and graded.get("horizon_bars") == plan.get("horizon_bars"), "grade_plan_conflict")
    need(type(plan.get("horizon_bars")) is int and plan["horizon_bars"] >= 1, "horizon_invalid")
    d_day, t_day = plan["decision_day"], plan["target_day"]
    need(date.fromisoformat(t_day) == next_trading_day(date.fromisoformat(d_day)), "target_not_next_trading_day")
    target = date.fromisoformat(t_day)
    need(ts(plan["bar_event_time"]).astimezone(TAIPEI_TZ).date().isoformat() == d_day, "plan_decision_day")
    need(ts(plan["window_closes_at"]) == submission_cutoff(target), "plan_window_not_governed")
    need(ts(plan["expires_at"]) == submission_cutoff(next_trading_day(target)), "plan_expiry_not_governed")
    decided, available = ts(plan["decision_time"]), ts(plan["bar_availability_ts"])
    need(ts(decision.get("timestamp")) == decided, "decision_time_mismatch")
    need(not in_regular_session(decided), "decision_inside_session")
    need(available <= decided < submission_cutoff(date.fromisoformat(t_day)), "decision_window")
    need(ts(plan["execution_target_bar_start"]) == session_bounds(date.fromisoformat(t_day))[0], "target_bar_start")
    # D data: the decided bucket's own recorded availability, never earlier than its row stamps.
    d_bars = session_bars(day_rows(store, code, d_day, now, official_conflicts=official_conflicts), freq, code, d_day)
    end = ts(plan["bar_event_time"])
    d_bar = [b for b in d_bars if ts(b["bar_end"]) == end and b.get("partial") is not True]
    need(len(d_bar) == 1 and ts(d_bar[0]["bar_availability_ts"]) == available, "decision_bar_availability_mismatch")
    # The producer's own decision price and bar identity (market_input_bar, market_data) must be that D bucket.
    for rec in (decision, pending["decision_out"]):
        meta, data = meta_of(rec), meta_of(rec).get("market_data")
        need(isinstance(data, dict), "decision_market_data_invalid")
        need(ts(meta["market_input_bar"]) == end and ts(data["event_time"]) == end
             and ts(meta["market_input_event_time"]) == end, "decision_bar_identity_mismatch")
        need(number(data["close"]) == number(d_bar[0]["close"]), "decision_price_not_d_bucket_close")
    check_snapshot_origin(chain, store, decision, pending["decision_out"], instrument, d_day, decided, available,
                          official_conflicts=official_conflicts)
    # Step 5: fill only from the real, reconciled D+1 first bucket of the planned frequency.
    t_rows = day_rows(store, code, t_day, now, official_conflicts=official_conflicts)
    t_bars = session_bars(t_rows, freq, code, t_day)
    first = native_bar(t_bars, session_bounds(date.fromisoformat(t_day))[0])
    need(settled.get("status") == STATUS_SETTLED and settled.get("settlement_mode") == SETTLEMENT_MODE, "not_delayed_simulated")
    fill = settled.get("fill")
    need(isinstance(fill, dict) and fill.get("settlement_mode") == SETTLEMENT_MODE, "missing_fill")
    need(fill.get("is_live_fill_evidence") is False and fill.get("execution_latency_claim") is None, "fill_claims_live")
    observed = ts(fill.get("price_observed_at"))
    t_close = session_bounds(date.fromisoformat(t_day))[1]
    need(observed == ts(first["bar_availability_ts"]) and observed > t_close, "fill_before_target_reconciled")
    need(observed >= max(ts(r["reconciled_at"]) for r in t_rows), "fill_before_reconciled_at")
    need(observed <= ts(plan["expires_at"]), "fill_after_expiry")
    need(ts(fill.get("bar_start")) == ts(first["bar_start"]), "fill_bar_mismatch")
    need(fill.get("price") == first.get("open"), "fill_price_not_observed_open")
    need(settled.get("plan") == plan, "settlement_plan_mismatch")
    # Step 6: grade only after the horizon bucket is available.
    need(graded.get("status") == GRADE_DONE and graded.get("settlement_mode") == SETTLEMENT_MODE, "grade_not_done")
    need(graded.get("price_observed_at") == fill["price_observed_at"], "grade_fill_mismatch")
    width = frequency_minutes(freq)
    per_session = bars_per_session(freq) + (1 if freq == "1m" else 0)
    index = min(plan["horizon_bars"], per_session) - 1
    want = session_bounds(date.fromisoformat(t_day))[0] + timedelta(minutes=index * width)
    horizon = native_bar(t_bars, want)
    need(ts(graded.get("horizon_bar_start")) == want, "grade_horizon_bar_mismatch")
    need(graded.get("entry_open") == fill["price"] and graded.get("exit_close") == horizon.get("close"), "grade_not_from_observed_bars")
    need(graded_at >= ts(horizon["bar_availability_ts"]) and graded_at >= observed, "graded_before_horizon_available")
    t_rec = read_original_record(store.root, t_day, code)
    instrument.check_day(t_rec)
    for record in (decision, pending, settled, graded, fill, pending["decision_out"], embedded):
        if record is not None:
            instrument.check_layer(record)
            instrument.check_layer(meta_of(record))
    for record in (decision, pending["decision_out"]):
        instrument.check_layer(meta_of(record)["market_data"])
        instrument.check_layer(meta_of(record)["market_input_lineage"])
    need((recovery_ts if t_rec.get("kind") == "readmitted" else ts)(t_rec["bar_availability_ts"]) <= graded_at,
         "graded_before_horizon_available")
    if t_rec.get("kind") == "readmitted":
        need(recovery_ts(t_rec["quarantine_quarantined_at"]) <= graded_at
             and recovery_ts(t_rec["quarantine_resolved_at"]) <= graded_at, "quarantine_not_yet_recorded")
    # Native grade() output must be self-consistent; a closing-session cut is its own ``truncated`` flag.
    gross = number(graded["exit_close"]) / number(graded["entry_open"]) - 1.0
    sign = -1.0 if str(settled.get("direction")).upper() == "SHORT" else 1.0
    need(math.isclose(number(graded["gross_return"]), gross, rel_tol=1e-9, abs_tol=1e-12)
         and math.isclose(number(graded["signed_return"]), sign * gross, rel_tol=1e-9, abs_tol=1e-12), "grade_return_mismatch")
    need(graded["truncated"] is (plan["horizon_bars"] > per_session or horizon.get("half_bucket") is True), "grade_truncated_mismatch")
    need(graded_at <= now, "future_time")
    return {"decision_id": did, "tenant_id": tenant, "persona": persona, "binding_id": pending["binding_id"],
            "replacement_binding_id": release_binding_id,
            "persona_id": chain_persona_id, "persona_capital_binding_id": chain_pcb,
            "symbol": symbol, "market": instrument.market, "decision_day": d_day, "target_day": t_day, "fill_price": fill["price"],
            "price_observed_at": fill["price_observed_at"], "graded_at": graded["graded_at"]}


def check_live(root, identities=(), now=None):
    """Native ``SignalDecisionUnavailable`` (code/detail only) plus a traceable in-session observation.

    The exception itself carries no time or identity, so the receipt must name the original
    it was read from and bind the observation to a passed chain's tenant, binding and symbol.
    """
    live = read_json(root / "live_intraday.json", "live_intraday.json")
    obs = live.get("observation")
    gaps = [f"live_intraday.json:{k}" for k in ("code", "detail") if live.get(k) in (None, "")]
    gaps += [f"live_intraday.json:observation.{k}" for k in
             ("source_ref", "observed_at", "decision_time", "tenant_id", "binding_id", "symbol")
             if not isinstance(obs, dict) or obs.get(k) in (None, "")]
    if gaps:
        raise Unproven("missing_native_fields", gaps)
    need(live["code"] == NO_LIVE and not live.get("fill") and live.get("status", "unavailable") == "unavailable",
         "live_intraday_not_unavailable")
    text(live["detail"], "live_detail_invalid")
    for node in replay_nodes(live):  # an unavailable feed can carry no fill/price/settlement evidence anywhere
        need(node.get("status", "unavailable") == "unavailable", "live_intraday_not_unavailable")
        for key, value in node.items():
            need(not (any(t in str(key).lower() for t in ("fill", "price", "settle", "execut"))
                      and value not in (None, "", {}, [], False)), "live_intraday_not_unavailable")
    not_replay(live, obs)
    seen, decided = ts(obs["observed_at"]), ts(obs["decision_time"])
    need(in_regular_session(seen) and in_regular_session(decided), "live_probe_outside_session")
    need(now is None or decided <= now, "future_time")
    need(seen <= decided and seen.astimezone(TAIPEI_TZ).date() == decided.astimezone(TAIPEI_TZ).date(), "live_observation_conflict")
    # the envelope, its metadata, the observation and its metadata: any identity they carry must be one value
    layers = (live, meta_of(live), obs, meta_of(obs))
    observed = InstrumentIdentity(obs["symbol"])
    for k in ("tenant_id", "binding_id"):
        need(ids(k, live, obs) == obs[k], "identity_conflict")
    key = (obs["tenant_id"], obs["binding_id"], observed.code)
    markets = {market for tenant, binding, code, market, _ in identities if (tenant, binding, code) == key}
    # Native-only receipts can match each other. An explicit observation
    # cannot confer its own venue on an unqualified chain.
    if observed.market is None:
        if len(markets) != 1:
            raise Unproven("live_observation_not_traceable", "live_intraday.json:observation.<passed chain identity>")
        observed.add_market(next(iter(markets)))
    for layer in layers:
        observed.check_layer(layer, "identity_conflict")
    carried = {k: ids(k, live, obs) for k in ("persona_id", "persona_capital_binding_id")}
    for k, v in carried.items():
        if v is not None:
            text(v, "identity_conflict")

    known_pcbs_by_binding = {}
    known_pids_by_binding = {}
    known_pids_by_pcb = {}
    for ident in identities:
        c_tenant, c_binding, _c_sym, _market, c_pairs = ident
        c_ids = dict(c_pairs)
        c_pid = c_ids.get("persona_id")
        c_pcb = c_ids.get("persona_capital_binding_id")
        c_rep = c_ids.get("replacement_binding_id")
        bindings = (c_binding, c_rep) if c_rep is not None else (c_binding,)
        for b_id in bindings:
            if c_pcb is not None:
                known_pcbs_by_binding.setdefault((c_tenant, b_id), set()).add(c_pcb)
            if c_pid is not None:
                known_pids_by_binding.setdefault((c_tenant, b_id), set()).add(c_pid)
        if c_pid is not None and c_pcb is not None:
            known_pids_by_pcb.setdefault((c_tenant, c_pcb), set()).add(c_pid)

    obs_tenant, obs_binding, _obs_sym = key
    pcb = carried["persona_capital_binding_id"]
    pid = carried["persona_id"]
    target_pcbs = set(known_pcbs_by_binding.get((obs_tenant, obs_binding), ()))
    target_pids = set(known_pids_by_binding.get((obs_tenant, obs_binding), ()))
    for known_pcb in target_pcbs:
        target_pids |= known_pids_by_pcb.get((obs_tenant, known_pcb), set())

    traceable = (
        observed.market in markets
        and len(target_pcbs) <= 1
        and len(target_pids) <= 1
        and (pcb is None or target_pcbs == {pcb})
        and (
            pid is None
            or (target_pids == {pid} if target_pids else (pcb is not None and target_pcbs == {pcb}))
        )
    )
    if not traceable:
        raise Unproven("live_observation_not_traceable", "live_intraday.json:observation.<passed chain identity>")
    return {"code": NO_LIVE, "source_ref": text(obs["source_ref"], "live_source_invalid"), "market": observed.market}


# ------------------------------------------------------------------ report
def conflicting_chains(chains):
    """Chains whose immutable originals disagree about one decision_id; unrelated decisions stay independent."""
    groups, prints = {}, {}
    for chain in chains:
        raw, found = {}, set()
        for name in ("decision", "pending", "settlement", "grade"):
            try:
                raw[name] = (chain / (name + ".json")).read_bytes()
                value = json.loads(raw[name])
            except (OSError, ValueError):
                raw[name] = raw.get(name)
                continue
            if isinstance(value, dict) and isinstance(value.get("decision_id"), str):
                found.add(value["decision_id"])
        prints[chain] = raw
        for did in found:
            groups.setdefault(did, []).append(chain)
    bad = set()
    for members in groups.values():
        if len(members) > 1 and len({tuple(sorted(prints[c].items())) for c in members}) > 1:
            bad.update(members)
    return bad


def section(report, name, fn, *args):
    try:
        report["checks"][name] = {"status": "passed", **fn(*args)}
    except Unproven as exc:
        report["checks"][name] = {"status": "unproven", "reason": exc.code}
        report["missing"].extend(as_list(exc.missing))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError, IntradayStoreError) as exc:
        report["checks"][name] = {"status": "failed", "reason": type(exc).__name__}


def evaluate(root, *, expected_backend=None, expected_frontend=None, expected_host=None,
             expected_store_path=None, now=None):
    root = Path(root)
    now = now or datetime.now(TAIPEI_TZ)
    report = {"checks": {}, "missing": []}
    section(report, "identity", check_identity, root, expected_backend, expected_frontend)
    section(report, "mount", check_mount, root, expected_host, expected_store_path, now)
    store_root = root / "store"
    official_conflicts = {}
    if not store_root.is_dir():
        report["checks"]["sessions"] = {"status": "unproven", "reason": "missing_original"}
        report["missing"].append("store/")
    else:
        sessions = check_sessions(store_root, now)
        for b in sessions["rejected_symbol_days"]:
            r = b.get("reason")
            if r in ("official_source_ref_conflict", "volume_basis_source_ref_conflict"):
                k = (b["date"], native(b["symbol"]))
                if k not in official_conflicts or r == "official_source_ref_conflict":
                    official_conflicts[k] = r
        enough = (sessions["session_count"] >= MIN_SESSIONS and bool(sessions["quarantined"])
                  and not sessions["missing_originals"]
                  and not any(b.get("quarantine") for b in sessions["rejected_symbol_days"]))
        reason = (None if enough else
                  "fewer_than_20_distinct_sessions" if sessions["session_count"] < MIN_SESSIONS else
                  "original_missing" if sessions["missing_originals"] else
                  "quarantine_record_rejected" if any(b.get("quarantine") for b in sessions["rejected_symbol_days"]) else
                  "no_quarantine_with_reason")
        report["checks"]["sessions"] = {"status": "passed" if enough else "unproven", "reason": reason, **sessions}
        report["missing"].extend(sessions["missing_originals"])
        if not enough and not sessions["quarantined"]:
            report["missing"].append("normalized/tw_price_1m_quarantine record")
    chains = sorted(p for p in (root / "chains").glob("*") if p.is_dir()) if (root / "chains").is_dir() else []
    if not chains:
        report["checks"]["chain"] = {"status": "unproven", "reason": "missing_original"}
        report["missing"].append("chains/<name>/")
    elif store_root.is_dir():
        conflicts = conflicting_chains(chains)
        for chain in chains:
            if chain in conflicts:
                report["checks"]["chain:" + chain.name] = {"status": "unproven", "reason": "conflicting_decision_originals"}
                report["missing"].append(f"chains/{chain.name}: one decision_id with differing originals")
                continue
            section(report, "chain:" + chain.name, check_chain, chain, IntradayStore(store_root), now, official_conflicts)
        report["checks"]["chain"] = {"status": "passed" if any(
            report["checks"]["chain:" + c.name]["status"] == "passed" for c in chains) else "unproven",
            "reason": None}
    else:
        report["checks"]["chain"] = {"status": "unproven", "reason": "store_missing"}
    idents = {(c["tenant_id"], c["binding_id"], native(c["symbol"]), c["market"],
               (("persona_id", c["persona_id"]),
                ("persona_capital_binding_id", c["persona_capital_binding_id"]),
                ("replacement_binding_id", c.get("replacement_binding_id"))))
              for k, c in report["checks"].items()
              if k.startswith("chain:") and c["status"] == "passed"}
    section(report, "live_intraday", check_live, root, idents, now)
    statuses = {c["status"] for k, c in report["checks"].items() if not k.startswith("chain:")}
    report["verdict"] = "failed" if "failed" in statuses else ("passed" if statuses == {"passed"} else "unproven")
    report["exit_code"] = 0 if report["verdict"] == "passed" else 1
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("receipts")
    parser.add_argument("--backend-sha")
    parser.add_argument("--frontend-sha")
    parser.add_argument("--host", help="expected hosted dev hostname")
    parser.add_argument("--store-path", help="expected INTRADAY_STORE_ROOT")
    args = parser.parse_args(argv)
    report = evaluate(args.receipts, expected_backend=args.backend_sha, expected_frontend=args.frontend_sha,
                      expected_host=args.host, expected_store_path=args.store_path)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
