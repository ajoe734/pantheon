#!/usr/bin/env python3
"""Re-key stored cmoney and Instagram board posts to one source identity per post.

Before SOURCE-SOCIAL-BOARD-PER-POST-DEDUPE-KEY-20261211 every post of one board page shared the
source dedupe key ``url:<board page>`` (URL normalization drops the ``#article-``/``#reel-``
fragment), so all posts hung under the first post's source record and the search index kept one
row per board. New ingests now key each post ``collector-post:<collector source>:<native post id>``.
This one-off tool gives the stored posts the same keys.

Per post (one new key) it writes, in this order, so an interrupted run resumes cleanly:

1. the post's own source record (an existing record with the new key, else the record whose id
   the post's first capture would have had, re-keyed in place, else a new record built from the
   post's first capture: own title, own event and available time);
2. every evidence bundle that holds one of the post's items: the owner id is appended to
   ``source_ids`` (nothing is removed);
3. every knowledge object of the post's evidence items: own source id, own title, own
   ``source_dedupe_key``/``available_time``, a fresh ``metadata.updated_at`` so the search index
   sweep re-reads it;
4. the evidence items last: ``source_id``/``source_dedupe_key``/``source_owner_id``. An evidence
   item still on a ``url:`` key is the "pending" marker, so a rerun only does the rest.

``evidence_dedupe_key`` and ids never change; ingest looks up the old page-keyed evidence key first
(``adopt_stored_capture_identity``), so replaying an old capture adds no evidence or knowledge.
Only the two connectors in
``SOCIAL_BOARD_POST_SOURCES`` are read or written. Dry-run is the default and writes nothing.

Run inside the source-ingest container through stdin (the repository code is the container's)::

    docker exec -i <source-ingest> python - [--apply] [--limit N] [--max-seconds S] < scripts/rekey_social_board_sources.py

It reads ``SOURCE_INGEST_EVIDENCE_DSN`` (or ``DATABASE_URL``) and ``SOURCE_INGEST_EVIDENCE_TABLE``.
The apply of a hosted database is a hosted write: run it only after the operator approved the
dry-run numbers.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = "pantheon.social-board-source-rekey.v1"
SAMPLE_LIMIT = 5
UNMAPPABLE_SAMPLE_LIMIT = 20
_DROPPED_SOURCE_METADATA = ("evidence_dedupe_key", "evidence_owner_id", "source_owner_id")


def _iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _iso(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return str(value)


def _size(record: Any) -> int:
    return len(json.dumps(record.to_dict(), sort_keys=True, ensure_ascii=True))


def _collector_source(item: Any) -> str:
    collector = item.metadata.get("collector")
    return str(collector.get("source_id") or "") if isinstance(collector, Mapping) else ""


# -- reading -----------------------------------------------------------------------------------
def scan_items_and_objects(repo: Any, collector_sources: Sequence[str]) -> tuple[list[Any], dict[str, list[Any]]]:
    """Evidence items of the two collector sources and their knowledge objects, keyed by item id.

    On PostgreSQL this is one filtered read per record type (the one-off scan); other repositories
    are listed and filtered in Python.
    """
    wanted = tuple(collector_sources)
    if hasattr(repo, "_fetch_records") and hasattr(repo, "table"):
        items = repo._fetch_records(
            f"SELECT payload FROM {repo.table} WHERE record_type = 'evidence_item' "
            "AND payload->'metadata'->'collector'->>'source_id' = ANY(%s)",
            (list(wanted),),
            "evidence_item",
        )
        ids = sorted({item.evidence_item_id for item in items})
        objects = repo._fetch_records(
            f"SELECT payload FROM {repo.table} WHERE record_type = 'knowledge_object' "
            "AND payload->>'evidence_item_id' = ANY(%s)",
            (ids,),
            "knowledge_object",
        ) if ids else []
    else:
        items = [item for item in repo.list_evidence_items() if _collector_source(item) in wanted]
        ids = {item.evidence_item_id for item in items}
        objects = [ko for ko in repo.list_knowledge_objects() if ko.evidence_item_id in ids]
    by_item: dict[str, list[Any]] = {}
    for ko in objects:
        by_item.setdefault(ko.evidence_item_id, []).append(ko)
    return items, by_item


# -- planning ----------------------------------------------------------------------------------
class PostPlan:
    def __init__(self, tenant: str | None, key: str, collector_source: str, post_id: str) -> None:
        self.tenant = tenant
        self.key = key
        self.collector_source = collector_source
        self.post_id = post_id
        self.pending: list[Any] = []  # evidence items still on the board key, oldest capture first
        self.done = 0
        self.owner_action = ""  # exists | rekey_in_place | create
        self.owner_id = ""
        self.owner_record: Any = None


def _capture_order(item: Any) -> tuple[str, str]:
    return (_iso(item.available_time) or "", item.evidence_item_id)


def build_plan(repo: Any, items: Iterable[Any], objects_by_item: Mapping[str, list[Any]]) -> dict[str, Any]:
    from services.source_ingestion.pipeline import social_board_post_key

    posts: dict[tuple[str | None, str], PostPlan] = {}
    unmappable: list[dict[str, str]] = []
    found: Counter[str] = Counter()
    objects_found: Counter[str] = Counter()
    for item in items:
        collector_source = _collector_source(item)
        found[collector_source] += 1
        objects_found[collector_source] += len(objects_by_item.get(item.evidence_item_id, ()))
        key = social_board_post_key(collector_source, item.metadata.get("post_id"))
        current = str(item.metadata.get("source_dedupe_key") or "")
        reason = ""
        if key is None:
            reason = "no_native_post_id"
        elif current != key and not current.startswith("url:"):
            reason = "unexpected_source_dedupe_key"
        elif current != key and not str(item.metadata.get("content_hash") or "").startswith("sha256:"):
            reason = "no_content_hash"
        if reason:
            unmappable.append({"collector_source": collector_source, "evidence_item_id": item.evidence_item_id,
                               "reason": reason, "post_id": str(item.metadata.get("post_id") or ""),
                               "source_dedupe_key": current})
            continue
        plan = posts.setdefault((item.tenant_id, key), PostPlan(item.tenant_id, key, collector_source, str(item.metadata["post_id"])))
        if current == key:
            plan.done += 1
        else:
            plan.pending.append(item)
    for plan in posts.values():
        plan.pending.sort(key=_capture_order)
        if plan.pending:
            _resolve_owner(repo, plan)
    return {"posts": posts, "unmappable": unmappable, "found": found, "objects_found": objects_found}


def _source_id_for(plan: PostPlan, item: Any) -> str:
    sha = str(item.metadata["content_hash"]).split(":", 1)[1]
    return f"collector:{plan.collector_source}:{plan.post_id}:{sha[:12]}"


def _resolve_owner(repo: Any, plan: PostPlan) -> None:
    existing = repo.get_source_record_by_dedupe_key(plan.key, tenant_id=plan.tenant)
    if existing is not None:
        plan.owner_action, plan.owner_id, plan.owner_record = "exists", existing.source_id, existing
        return
    for item in plan.pending:
        candidate = repo.get_source_record(_source_id_for(plan, item), tenant_id=plan.tenant)
        if candidate is not None:
            plan.owner_action, plan.owner_id, plan.owner_record = "rekey_in_place", candidate.source_id, candidate
            return
    plan.owner_action, plan.owner_id = "create", _source_id_for(plan, plan.pending[0])


def report(plan: Mapping[str, Any], collector_sources: Sequence[str]) -> dict[str, Any]:
    connectors: dict[str, Any] = {}
    for source in collector_sources:
        mine = [p for p in plan["posts"].values() if p.collector_source == source]
        pending = [p for p in mine if p.pending]
        unmappable = [u for u in plan["unmappable"] if u["collector_source"] == source]
        connectors[source] = {
            "evidence_items_found": plan["found"].get(source, 0),
            "knowledge_objects_found": plan["objects_found"].get(source, 0),
            "posts": len(mine),
            "posts_pending": len(pending),
            "posts_already_per_post": len(mine) - len(pending),
            "evidence_items_pending": sum(len(p.pending) for p in pending),
            "source_records_to_create": sum(p.owner_action == "create" for p in pending),
            "source_records_to_rekey_in_place": sum(p.owner_action == "rekey_in_place" for p in pending),
            "source_records_existing": sum(p.owner_action == "exists" for p in pending),
            "new_keys_sample": [p.key for p in pending[:SAMPLE_LIMIT]],
            "unmappable_rows": len(unmappable),
            "unmappable_reasons": dict(Counter(u["reason"] for u in unmappable)),
            "unmappable_sample": unmappable[:UNMAPPABLE_SAMPLE_LIMIT],
        }
    return connectors


# -- applying ----------------------------------------------------------------------------------
def _owner_record(plan: PostPlan, repo: Any, now: str) -> Any:
    from services.source_ingestion.connectors.base import SourceRecord

    first = plan.pending[0]
    if plan.owner_action == "rekey_in_place":
        old = plan.owner_record
        metadata = {**old.metadata, "source_dedupe_key": plan.key}
        return SourceRecord(old.source_id, old.connector_id, old.source_type.value, old.title, old.content_ref,
                            old.status.value, metadata, old.trace_id, old.created_at)
    old_owner = repo.get_source_record(first.source_id, tenant_id=plan.tenant)
    if old_owner is None:
        raise RuntimeError(f"board owner {first.source_id} of {first.evidence_item_id} is missing")
    metadata = {k: v for k, v in first.metadata.items() if k not in _DROPPED_SOURCE_METADATA}
    metadata["source_dedupe_key"] = plan.key
    return SourceRecord(plan.owner_id, old_owner.connector_id, "social", first.citation_label, first.content_ref,
                        "normalized", metadata, first.trace_refs[0] if first.trace_refs else "",
                        str(first.metadata.get("ingest_time") or _iso(first.available_time) or now))


def _rekey_object(ko: Any, item: Any, plan: PostPlan, now: str) -> Any:
    data = ko.to_dict()
    data["source_id"] = plan.owner_id
    data["title"] = item.citation_label
    metadata = dict(data.get("metadata") or {})
    metadata["source_dedupe_key"] = plan.key
    available = _iso(item.available_time)
    if available:
        metadata["available_time"] = available
    pit = item.metadata.get("pit")
    if pit:
        metadata["pit"] = pit
    else:
        metadata.pop("pit", None)
    metadata["updated_at"] = now
    data["metadata"] = metadata
    return type(ko).from_dict(data)


def _rekey_item(item: Any, plan: PostPlan) -> Any:
    data = item.to_dict()
    data["source_id"] = plan.owner_id
    metadata = dict(data["metadata"])
    metadata["source_dedupe_key"] = plan.key
    metadata["source_owner_id"] = plan.owner_id
    data["metadata"] = metadata
    return type(item).from_dict(data)


BATCH_POSTS = 50


def apply_plan(
    repo: Any,
    plan: Mapping[str, Any],
    objects_by_item: Mapping[str, list[Any]],
    *,
    limit: int | None = None,
    deadline: float | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Apply in batches of up to ``BATCH_POSTS`` posts; limit and deadline are checked between batches.

    Within a batch the writes are ordered source records, bundles, knowledge objects, evidence items,
    so the evidence item (the pending marker) is only rewritten after everything it depends on.
    """
    stamp = now or _iso_now()
    pending = sorted((p for p in plan["posts"].values() if p.pending), key=lambda p: (p.collector_source, p.key))
    written: Counter[str] = Counter()
    bytes_written = 0
    posts_done = 0
    while posts_done < len(pending):
        if (limit is not None and posts_done >= limit) or (deadline is not None and time.monotonic() >= deadline):
            break
        size = BATCH_POSTS if limit is None else min(BATCH_POSTS, limit - posts_done)
        batch = pending[posts_done:posts_done + size]
        owners: dict[str, Any] = {}
        for post in batch:
            if post.owner_action != "exists":
                owner = _owner_record(post, repo, stamp)
                stored = repo.add_source_record(owner)
                if stored.source_id != owner.source_id:
                    raise RuntimeError(f"source key {post.key} is owned by {stored.source_id}, not {owner.source_id}")
                written["source_records"] += 1
                bytes_written += _size(owner)
        # Every bundle gains the owner ids of all its posts in one write.
        bundle_owners: dict[tuple[str | None, str], list[str]] = {}
        for post in batch:
            for item in post.pending:
                for ko in objects_by_item.get(item.evidence_item_id, ()):
                    ids = bundle_owners.setdefault((ko.tenant_id, ko.evidence_bundle_id), [])
                    if post.owner_id not in ids:
                        ids.append(post.owner_id)
        for (tenant, bundle_id), owner_ids in bundle_owners.items():
            bundle = repo.get_bundle(bundle_id, tenant_id=tenant)
            missing = [o for o in owner_ids if bundle is not None and o not in bundle.source_ids]
            if missing:
                data = bundle.to_dict()
                data["source_ids"] = [*bundle.source_ids, *missing]
                updated = type(bundle).from_dict(data)
                repo.add_bundle(updated)
                written["evidence_bundles"] += 1
                bytes_written += _size(updated)
        for post in batch:
            for item in post.pending:
                for ko in objects_by_item.get(item.evidence_item_id, ()):
                    rekeyed = _rekey_object(ko, item, post, stamp)
                    repo.add_knowledge_object(rekeyed)
                    written["knowledge_objects"] += 1
                    bytes_written += _size(rekeyed)
        for post in batch:
            for item in post.pending:
                rekeyed_item = _rekey_item(item, post)
                repo.add_evidence_item(rekeyed_item)
                written["evidence_items"] += 1
                bytes_written += _size(rekeyed_item)
        posts_done += len(batch)
    return {"posts_rekeyed": posts_done, "posts_remaining": len(pending) - posts_done,
            "rows_written": dict(written), "bytes_written": bytes_written}


def _estimate_bytes(repo: Any, plan: Mapping[str, Any], objects_by_item: Mapping[str, list[Any]]) -> int:
    """Bytes the apply would write: items, knowledge objects, one source record per post, each bundle once."""
    total = 0
    bundles: set[tuple[str | None, str]] = set()
    for post in plan["posts"].values():
        if not post.pending:
            continue
        if post.owner_action != "exists":
            total += _size(post.pending[0])  # a source record is built from its first item and is as large
        for item in post.pending:
            total += _size(item)
            for ko in objects_by_item.get(item.evidence_item_id, ()):
                total += _size(ko)
                bundles.add((ko.tenant_id, ko.evidence_bundle_id))
    for tenant, bundle_id in bundles:
        bundle = repo.get_bundle(bundle_id, tenant_id=tenant)
        if bundle is not None:
            total += _size(bundle)
    return total


# -- entry point -------------------------------------------------------------------------------
def run(repo: Any, *, apply: bool = False, limit: int | None = None, max_seconds: float | None = None,
        now: str | None = None) -> dict[str, Any]:
    from services.source_ingestion.pipeline import SOCIAL_BOARD_POST_SOURCES

    sources = tuple(SOCIAL_BOARD_POST_SOURCES)
    started = time.monotonic()
    items, objects_by_item = scan_items_and_objects(repo, sources)
    plan = build_plan(repo, items, objects_by_item)
    out: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "mode": "apply" if apply else "dry_run",
        "connectors": report(plan, sources),
        "unmappable_rows_total": len(plan["unmappable"]),
        "scan_seconds": round(time.monotonic() - started, 3),
    }
    if apply:
        deadline = started + max_seconds if max_seconds else None
        out["applied"] = apply_plan(repo, plan, objects_by_item, limit=limit, deadline=deadline, now=now)
    else:
        out["estimated_bytes_to_write"] = _estimate_bytes(repo, plan, objects_by_item)
    out["runtime_seconds"] = round(time.monotonic() - started, 3)
    return out


def build_repository(dsn: str | None = None, table: str | None = None) -> Any:
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository

    dsn = dsn or os.getenv("SOURCE_INGEST_EVIDENCE_DSN") or os.getenv("DATABASE_URL")
    if not dsn:
        raise SystemExit("SOURCE_INGEST_EVIDENCE_DSN or DATABASE_URL is required")
    return PostgresSourceEvidenceRepository(
        dsn=dsn,
        table=table or os.getenv("SOURCE_INGEST_EVIDENCE_TABLE", "source_ingest.source_evidence"),
        bootstrap=False,
        startup_replay=False,
    )


def main(argv: Sequence[str] | None = None, repo: Any = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="write; the default is a dry run that writes nothing")
    parser.add_argument("--limit", type=int, default=None, help="apply at most this many posts per run (resumable)")
    parser.add_argument("--max-seconds", type=float, default=None, help="stop applying after this many seconds")
    parser.add_argument("--dsn", default=None)
    parser.add_argument("--table", default=None)
    args = parser.parse_args(argv)
    result = run(repo if repo is not None else build_repository(args.dsn, args.table),
                 apply=args.apply, limit=args.limit, max_seconds=args.max_seconds)
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
