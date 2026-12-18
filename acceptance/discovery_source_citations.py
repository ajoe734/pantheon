"""Check W2 citations in a matched pair of standalone SQLite snapshots.

Run with python -m acceptance.discovery_source_citations --help. Use frozen,
checkpointed backups only. The ledger retains extracted cards even when the
compiler skipped draft creation. Neither queue completion nor a news claim
establishes paper or weekly community coverage.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from jsonschema import Draft7Validator

from services.source_ingestion.connectors.base import SourceRecord
from services.source_ingestion.connectors.collector_bundle import (
    COMMUNITY_THEME_MAX_BODY_CHARS,
    COMMUNITY_THEME_MAX_POSTS,
    _TAIPEI_TZ,
    _feature_time,
    _theme_week_bounds,
)
from services.source_ingestion.distillation_worker import (
    PRUNED_PAYLOAD_JSON,
    source_version_digest_matches,
)
from services.source_ingestion.hypothesis_card import (
    CardRejected,
    extraction_origin,
    hypothesis_card_contract_schema,
    stored_text,
    verify_cited_spans,
)

ORIGINS = ("paper", "community_theme")
SCHEMA = Draft7Validator(hypothesis_card_contract_schema())


def _snapshot(path: Path) -> sqlite3.Connection:
    path = path.resolve(strict=True)
    # immutable avoids creating WAL sidecars but would ignore uncheckpointed data.
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal")):
        raise ValueError("standalone snapshot required")
    return sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)


def _weekly_theme(source: SourceRecord) -> bool:
    """Check the weekly collector identity and its links to the underlying posts."""
    meta = source.metadata
    theme = meta.get("community_theme")
    posts = meta.get("source_records")
    body = meta.get("body")
    if not isinstance(theme, dict) or not isinstance(body, str) or len(body) > COMMUNITY_THEME_MAX_BODY_CHARS:
        return False
    if not isinstance(posts, list) or not 1 <= len(posts) <= COMMUNITY_THEME_MAX_POSTS:
        return False
    # The header counts selected posts before clipping. Only included posts
    # get a source record and one line after the two v1 header lines.
    included = theme.get("selected_post_count")
    lines = body.split("\n")
    if type(included) is not int or included != len(posts) or len(lines) != included + 2:
        return False
    week = theme.get("iso_week")
    platform = theme.get("platform")
    collector = theme.get("collector_source_id")
    if not all(isinstance(v, str) and v.strip() == v and v for v in (week, platform, collector)):
        return False
    start, end, close = _theme_week_bounds(week)
    iso_year, iso_week, _ = start.isocalendar()
    if week != f"{iso_year:04d}-W{iso_week:02d}":
        return False
    # Match the exact v1 header segments; keep pre-clipping selected count
    # distinct from selected_post_count (actual included rows).
    header = lines[0].split(" | ")
    candidate_count = theme.get("candidate_post_count")
    unique_authors = theme.get("unique_authors")
    downweighted = theme.get("author_dominance_downweighted")
    if (
        len(header) != 6
        or header[0] != "Weekly community theme digest"
        or header[1] != f"platform={platform}"
        or header[2] != f"week={week} ({start.isoformat()}..{end.isoformat()} Asia/Taipei)"
        or not header[3].startswith("selected=")
        or type(candidate_count) is not int
        or type(unique_authors) is not int
        or unique_authors < 0
        or type(downweighted) is not bool
        or header[4] != f"unique_authors={unique_authors}"
        or header[5] != f"author_dominance_downweighted={'true' if downweighted else 'false'}"
        or not lines[1].startswith("Summary signals: ")
    ):
        return False
    pre_selected, slash, candidates = header[3].removeprefix("selected=").partition("/")
    if (
        not slash
        or not (pre_selected.isascii() and pre_selected.isdigit() and pre_selected == str(int(pre_selected)))
        or candidates != str(candidate_count)
        or not included <= int(pre_selected) <= min(COMMUNITY_THEME_MAX_POSTS, candidate_count)
    ):
        return False
    # The collector may receive its tenant stamp during normalization.
    suffix = f"{collector}:{platform}:{week}"
    identities = (f"collector-theme:{suffix}", f"collector-theme:{source.tenant_id}:{suffix}")
    # The queue digest binds the entire record, including any inconsistent
    # fields. Check the collector's own body hash and references independently.
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    available = datetime.fromisoformat(meta["available_time"])
    for index, (line, post) in enumerate(zip(lines[2:], posts), start=1):
        if not isinstance(post, dict):
            return False
        if not all(isinstance(post.get(key), str) and post[key].strip() for key in ("source_id", "post_id")):
            return False
        # The collector groups by local event day. Late arrivals can become
        # available after week close, up to the digest's availability time.
        event = _feature_time(post["event_time"])
        day = event.astimezone(_TAIPEI_TZ).date()
        if not start <= day <= end:
            return False
        if not event <= _feature_time(post["available_time"]) <= available:
            return False
        # Excerpts can quote the row syntax. Bind only the leading fields.
        identity, _, details = line.partition(" | date=")
        if identity != f"[{index}] post_id={post['post_id']}" or not details.startswith(f"{day} | engagement="):
            return False
    return (
        source.source_id in identities
        and meta.get("content_hash") == f"sha256:{digest}"
        and source.content_ref == f"collector-theme://{collector}/{platform}/{week}/{digest[:16]}"
        and meta.get("record_kind") == meta.get("origin") == "community_theme"
        and meta.get("kind") == "theme_digest"
        and theme.get("schema_version") == "community_theme_digest.v1"
        and theme.get("timezone") == "Asia/Taipei"
        and platform == meta.get("platform")
        and theme.get("week_start") == start.isoformat()
        and theme.get("week_end") == end.isoformat()
        and datetime.fromisoformat(theme["week_close_utc"]) == close
        and available >= close
    )


def _check_card(card: dict, source: SourceRecord, counts: Counter) -> None:
    counts["cards"] += 1
    text = stored_text(source.metadata)
    if not text:
        counts["missing_text"] += 1
        return
    groups = [card]
    groups.extend(card[k] for k in ("screen_idea", "entry_idea") if k in card)
    groups.extend(card.get("predictions", []))
    valid = True
    for group in groups:
        for span in group["cited_spans"]:
            counts["citations"] += 1
            try:
                # The verifier edits offsets in place and may quote input in exceptions.
                repaired = verify_cited_spans(
                    {"cited_spans": [span.copy()]}, text=text, source_record_id=source.source_id,
                )
            except CardRejected:
                counts["rejected"] += 1
                valid = False
            else:
                counts["reanchored" if repaired else "original_offsets"] += 1
    if valid:
        counts["verified_cards"] += 1


def _inspect(
    queue: sqlite3.Connection, sid: str, digest: str, raw_card: str,
    tenant: str, since: int, totals: dict[str, Counter],
) -> str | None:
    # The service-wide ledger has no tenant column. Bind its exact key to
    # one outbox row before reading or attributing the corresponding snapshot.
    rows = queue.execute(
        """SELECT tenant_id, source_type, enqueued_at, event_version FROM distillation_outbox
           WHERE source_id = ? AND source_digest = ?""", (sid, digest),
    ).fetchmany(2)
    if len(rows) != 1:
        return "unbound_card"
    owner, family, enqueued_at, version = rows[0]
    if not owner:
        return "unbound_card"
    if owner != tenant or enqueued_at < since:
        return None
    card = json.loads(raw_card)
    if not isinstance(card, dict):
        return "invalid_card"
    origin = card.get("origin")
    if family not in ("paper", "social") and origin not in ORIGINS:
        return None
    row = queue.execute(
        """SELECT payload_json, event_version FROM distillation_source_versions
           WHERE source_id = ? AND source_digest = ?""", (sid, digest),
    ).fetchone()
    if not row or row[0] == PRUNED_PAYLOAD_JSON:
        return "missing_version"
    if version != "source_record.normalized.v1" or row[1] != version:
        return "invalid_source"
    payload = json.loads(row[0])
    if not isinstance(payload, dict) or payload.get("source_id") != sid or payload.get("source_type") != family:
        return "source_mismatch"
    if payload.get("status") != "normalized" or not isinstance(payload.get("metadata"), dict):
        return "invalid_source"
    source = SourceRecord.from_dict(payload)
    if source.source_id != sid:
        return "source_mismatch"
    if source.metadata.get("tenant_id") != tenant:
        return "tenant_mismatch"
    if not source_version_digest_matches(source, digest):
        return "digest_mismatch"
    if origin != extraction_origin(family, source.metadata):
        return "origin_mismatch"
    if origin == "book":
        return None
    if origin not in ORIGINS or not SCHEMA.is_valid(card):
        return "invalid_card"
    if origin == "community_theme" and not _weekly_theme(source):
        return "invalid_weekly_theme"
    _check_card(card, source, totals[origin])
    return None


def check(ledger: Path, queue: Path, tenant: str, since: int = 0) -> dict:
    fields = ("cards", "verified_cards", "citations", "original_offsets", "reanchored", "rejected", "missing_text")
    totals = {origin: Counter(dict.fromkeys(fields, 0)) for origin in ORIGINS}
    errors = Counter()
    try:
        if not tenant.strip() or since < 0:
            raise ValueError("invalid scope")
        with closing(_snapshot(ledger)) as cards, closing(_snapshot(queue)) as jobs:
            for sid, digest, raw in cards.execute("SELECT source_id, digest, card FROM cards"):
                try:
                    reason = _inspect(jobs, sid, digest, raw, tenant, since, totals)
                except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
                    reason = "malformed_record"
                if reason:
                    errors[reason] += 1
    except (OSError, sqlite3.Error, ValueError):
        errors["snapshot_unavailable"] += 1
    missing = [origin for origin, counts in totals.items() if not counts["verified_cards"]]
    failed = errors or missing or any(c["rejected"] or c["missing_text"] for c in totals.values())
    return {"verdict": "failed" if failed else "passed", "origins": totals,
            "missing_origins": missing, "errors": errors, "enqueued_since": since}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--queue", type=Path, required=True)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument(
        "--since", type=int, default=0,
        help="Inclusive outbox enqueue time in Unix seconds (default 0 scans all cards). "
             "The queue can prune source text seven days after processing by default. "
             "A pruned version in scope fails verification with missing_version.",
    )
    args = parser.parse_args(argv)
    report = check(args.ledger, args.queue, args.tenant_id, args.since)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["verdict"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
