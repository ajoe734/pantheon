"""Indexed, in-process Taiwan capital events. No network or run-file enumeration.

The accepted ingest owner (``services.source_ingestion.pipeline``) publishes this
projection only after the authoritative committed source receipt, delivery
acknowledgement, watermark update, and observed-state write all succeed, and
durably recovers pending committed receipts idempotently on restart or subsequent
verified runs. Adapter verification, raw caching, run-file writes, and delivery
acknowledgement alone never publish it; no timer or second commit authority is
introduced here.
Normalized run files remain bounded evidence; SQLite retains business corrections
under a stable event id. A missing projection is unavailable, never evidence that
a symbol had no corporate action.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

DATASET = "tw_corporate_action"
SOURCE_ID = "collector-tw-corporate-actions"
MAX_DATABASE_BYTES = 128 * 1024 * 1024
MAX_REVISIONS = 100_000
MAX_ROW_BYTES = 16 * 1024
MAX_SYMBOLS = 10_000
MAX_SPAN_DAYS = 800
KINDS = frozenset({"split", "reverse_split", "par_value_change", "capital_reduction", "stock_dividend", "cash_dividend", "rights_issue", "unclassified"})
_VOLATILE = frozenset({"provenance", "available_time", "revision_id", "supersedes_revision", "response_sha256", "bundle_run_id", "raw_fields", "api_endpoint"})


class CorporateActionUnavailable(ValueError):
    """Missing or malformed official event evidence; consumers must fail closed."""


def action_id(venue: str, symbol: str, kind: str, effective: str) -> str:
    if venue not in {"TWSE", "TPEx"} or not re.fullmatch(r"[0-9A-Za-z]{4,6}", symbol) or kind not in KINDS:
        raise CorporateActionUnavailable("invalid corporate-action identity")
    if date.fromisoformat(effective).isoformat() != effective:
        raise CorporateActionUnavailable("effective_date must be an ISO session date")
    return f"{venue}:{symbol}:{kind}:{effective}"


def _path(root: str | Path) -> Path:
    return Path(root) / "normalized" / DATASET / "actions.sqlite3"


def _json(row: Mapping[str, Any]) -> str:
    return json.dumps(dict(row), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _timestamp(value: str) -> str:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise CorporateActionUnavailable("available_time must have a timezone")
    return stamp.astimezone(timezone.utc).isoformat()


def persist_verified_actions(root: str | Path, rows: Sequence[Mapping[str, Any]]) -> None:
    """Publish accepted rows in one transaction; replay does not add revisions.

    Internal index writer invoked by ``IngestPipelineService`` only after the
    existing authoritative committed source receipt succeeds; not a separate
    commit authority.

    Retains all distinct corrections; no history eviction. Capacity refuses a
    write so the controller cannot acknowledge it. No writer timer or thread.
    """
    prepared = []
    for row in rows:
        item = dict(row)
        expected = action_id(item["venue"], item["symbol"], item["action_type"], item["effective_date"])
        if item.get("action_id") != expected or item.get("dataset") != DATASET:
            raise CorporateActionUnavailable("corporate-action identity mismatch")
        available = _timestamp(item["available_time"])
        business = {k: v for k, v in item.items() if k not in _VOLATILE}
        digest = hashlib.sha256(_json(business).encode()).hexdigest()
        payload = _json(item)
        if len(payload.encode()) > MAX_ROW_BYTES:
            raise CorporateActionUnavailable("corporate-action row exceeds 16 KiB")
        prepared.append((item, available, digest, payload))
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        conn = sqlite3.connect(path, timeout=5)
        try:
            with conn:
                conn.execute("PRAGMA max_page_count=32768")  # 128 MiB at the required 4096-byte pages
                if conn.execute("PRAGMA page_size").fetchone()[0] != 4096:
                    raise CorporateActionUnavailable("unexpected corporate-action database page size")
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS revisions (
                        seq INTEGER PRIMARY KEY, action_id TEXT NOT NULL, venue TEXT NOT NULL,
                        symbol TEXT NOT NULL, effective_date TEXT NOT NULL, halt_start TEXT,
                        resume_date TEXT, available_time TEXT NOT NULL, business_sha TEXT NOT NULL,
                        payload TEXT NOT NULL, supersedes INTEGER);
                    CREATE INDEX IF NOT EXISTS action_sessions ON revisions(venue,symbol,effective_date);
                    CREATE INDEX IF NOT EXISTS action_halts ON revisions(venue,symbol,halt_start);
                    CREATE INDEX IF NOT EXISTS action_versions ON revisions(action_id,available_time,seq);
                """)
                conn.execute("BEGIN IMMEDIATE")
                count = conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
                for item, available, digest, payload in prepared:
                    previous = conn.execute(
                        "SELECT seq,business_sha,available_time FROM revisions WHERE action_id=? ORDER BY available_time DESC,seq DESC LIMIT 1",
                        (item["action_id"],)).fetchone()
                    if previous and (previous[1] == digest or available < previous[2]):
                        continue  # identical observation or an older backfill cannot replace a correction
                    if previous and available == previous[2]:
                        raise CorporateActionUnavailable("conflicting corporate actions at the same observation time")
                    count += 1
                    if count > MAX_REVISIONS:
                        raise CorporateActionUnavailable("corporate-action revision cap reached; archive before resuming")
                    conn.execute("INSERT INTO revisions(action_id,venue,symbol,effective_date,halt_start,resume_date,available_time,business_sha,payload,supersedes) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                 (item["action_id"], item["venue"], item["symbol"], item["effective_date"],
                                  item.get("halt_start"), item.get("resume_date"), available, digest, payload,
                                  previous[0] if previous else None))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise CorporateActionUnavailable(f"official corporate-action index write failed: {exc}") from exc


def read_corporate_actions(
    root: str | Path, symbols: Sequence[str], start_session: str, end_session: str,
    *, as_of: str | None = None,
) -> dict[str, Any]:
    """Return events and overlapping [halt_start,resume_date) windows.

    Bare codes query both venues; canonical ``0050.TWSE`` / ``5278.TPEx``
    restrict the venue. Range endpoints are inclusive. ``as_of`` excludes
    observations not yet available and selects the latest known correction.
    Cost: <=4 indexed range probes per bare code (<=2 for a venue-qualified
    code), plus one indexed revision lookup per matched action; never a
    filesystem scan, HTTP call, or whole-store read.
    Empty actions mean no *stored* event, not proven complete venue coverage.
    """
    if isinstance(symbols, (str, bytes)) or not 1 <= len(symbols) <= MAX_SYMBOLS:
        raise ValueError("symbols must contain 1..10000 codes")
    first, last = date.fromisoformat(start_session), date.fromisoformat(end_session)
    if first.isoformat() != start_session or last.isoformat() != end_session or not 0 <= (last-first).days <= MAX_SPAN_DAYS:
        raise ValueError("session range must be canonical ISO dates spanning at most 800 days")
    requested = set()
    for value in symbols:
        match = re.fullmatch(r"([0-9A-Za-z]{4,6})(?:\.(TWSE|TPEx))?", value)
        if not match:
            raise ValueError("invalid Taiwan symbol")
        requested.update((venue, match[1]) for venue in ([match[2]] if match[2] else ["TWSE", "TPEx"]))
    path = _path(root)
    if not path.is_file():
        raise CorporateActionUnavailable("official corporate-action store has not been ingested")
    cutoff = _timestamp(as_of) if as_of else "9999"
    found: dict[str, dict[str, Any]] = {}
    try:
        # mode=ro means this function never creates a file or journal.
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5) as conn:
            for venue, symbol in sorted(requested):
                matches = conn.execute("""
                    SELECT action_id FROM revisions INDEXED BY action_sessions
                    WHERE venue=? AND symbol=? AND effective_date>=? AND effective_date<=?
                    UNION
                    SELECT action_id FROM revisions INDEXED BY action_halts
                    WHERE venue=? AND symbol=? AND halt_start<=? AND resume_date>?
                """, (venue,symbol,start_session,end_session,venue,symbol,end_session,start_session))
                for (event,) in matches:
                    record = conn.execute("SELECT seq,payload,supersedes FROM revisions WHERE action_id=? AND available_time<=? ORDER BY available_time DESC,seq DESC LIMIT 1", (event,cutoff)).fetchone()
                    if record:
                        row = json.loads(record[1])
                        # A correction can move the halt window away from this query.
                        if (start_session <= row["effective_date"] <= end_session or
                            row.get("halt_start") and row["halt_start"] <= end_session and row.get("resume_date", "") > start_session):
                            found[event] = {**row, "revision_id": record[0], "supersedes_revision": record[2]}
    except (sqlite3.Error, json.JSONDecodeError) as exc:
        raise CorporateActionUnavailable("official corporate-action index is unreadable") from exc
    actions = sorted(found.values(), key=lambda r: (r["effective_date"],r["action_id"]))
    return {"schema_version": "tw_corporate_action_read.v1", "actions": actions,
            "halt_windows": [{"action_id": r["action_id"], "symbol": r["symbol"], "venue": r["venue"],
                              "halt_start": r["halt_start"], "resume_date": r["resume_date"]} for r in actions
                             if r.get("halt_start") and r.get("resume_date") and r["halt_start"] <= end_session and r["resume_date"] > start_session],
            "coverage": "stored_official_events_only; absence_is_not_complete_coverage"}


def main(argv: Sequence[str] | None = None) -> int:
    """Read-only acceptance, run by the market-data owner after installation."""
    import argparse
    import math

    parser = argparse.ArgumentParser(description="Read-only official Taiwan capital-event acceptance")
    parser.add_argument("--root", required=True, type=Path, help="Existing source-ingest market_data_store root")
    args = parser.parse_args(argv)
    checks = []
    for symbol,start,resume,reference,quantity in (
        ("0050","2025-06-11","2025-06-18",47.16,4),
        ("00631L","2026-03-25","2026-03-31",20.14,22),
        ("6669","2026-09-02","2026-09-02",2614.99,2.9828),
    ):
        result = read_corporate_actions(args.root,[f"{symbol}.TWSE"],start,resume)
        matches = [r for r in result["actions"] if r["effective_date"] == resume and r["adjustment_eligible"]]
        ok = len(matches) == 1
        if ok:
            row = matches[0]
            ok = math.isclose(row["reference_price"],reference) and math.isclose(row["quantity_factor"],quantity)
            ok = ok and (symbol == "6669" or (row.get("halt_start") == start and row.get("resume_date") == resume))
            ok = ok and bool(row.get("response_sha256") and row.get("bundle_run_id"))
        checks.append({"symbol":symbol,"passed":bool(ok)})
    for symbol,day in (("2317","2025-07-30"),("3665","2026-06-10")):
        result = read_corporate_actions(args.root,[f"{symbol}.TWSE"],day,day)
        checks.append({"symbol":symbol,"passed":not any(r["adjustment_eligible"] for r in result["actions"])})
    print(json.dumps({"schema_version":"tw_corporate_action_acceptance.v1","checks":checks,
                      "passed":all(c["passed"] for c in checks)},sort_keys=True))
    return 0 if all(c["passed"] for c in checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
