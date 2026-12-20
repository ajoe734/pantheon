"""Check post links on re-enqueued collector records with valid version digests."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from acceptance import discovery_source_citations as probe
from acceptance.test_discovery_source_citations import PAPER, QUOTE, TENANT, snapshots, theme  # noqa: F401
from services.source_ingestion.connectors.collector_bundle import (
    COMMUNITY_THEME_MAX_BODY_CHARS,
    COMMUNITY_THEME_MAX_POSTS,
    community_theme_rows_from_ledger,
    community_theme_rows_to_records,
)


def _digest(count, *, excerpt=QUOTE, title="", prefix="post-"):
    # Distinct authors and equal timestamps isolate the engagement ordering.
    ledger = {
        str(i): {
            "kind": "theme_post", "tenant_id": TENANT, "platform": "ptt",
            "week": "2026-W47", "day": "2026-11-19", "author": f"hashed-{i}",
            "event_time": "2026-11-18T16:00:00Z", "available": "2026-11-23T01:00:00Z",
            "first_seen": "2026-11-23T01:00:00Z", "source_id": f"raw-{i}",
            "post_id": f"{prefix}{i}", "engagement": i, "excerpt": excerpt, "title": title,
        }
        for i in range(1, count + 1)
    }
    rows = community_theme_rows_from_ledger(ledger, now=datetime(2026, 11, 24, tzinfo=timezone.utc))
    record, = community_theme_rows_to_records(rows, connector_id="social", collector_source_id="ptt")
    return record


def _with_body(record, body):
    # Keep both collector hash bindings intact so they cannot mask a row error.
    digest = hashlib.sha256(body.encode()).hexdigest()
    return replace(record, metadata=dict(record.metadata, body=body, content_hash=f"sha256:{digest}"),
                   content_ref=record.content_ref.rsplit("/", 1)[0] + "/" + digest[:16])


def _check_cli(snapshots, capsys, record, *, valid):
    ledger, queue, add = snapshots
    add(PAPER, "paper")
    add(record, "community_theme")
    code = probe.main(["--ledger", str(ledger), "--queue", str(queue), "--tenant-id", TENANT])
    report = json.loads(capsys.readouterr().out)
    assert code == (0 if valid else 1)
    assert report["errors"] == ({} if valid else {"invalid_weekly_theme": 1})
    assert report["missing_origins"] == ([] if valid else ["community_theme"])
    assert report["origins"]["paper"]["verified_cards"] == 1
    assert report["origins"]["community_theme"]["verified_cards"] == int(valid)


def test_replaced_post_id_with_fresh_digest(snapshots, capsys, theme):
    theme.metadata["source_records"][0]["post_id"] = "post-10"
    _check_cli(snapshots, capsys, theme, valid=False)


@pytest.mark.parametrize("change", ["none", "reverse", "missing", "extra", "day", "ordinal", "prefix"])
def test_match_formal_rows_in_collector_order(snapshots, capsys, change):
    record = _digest(3)
    posts = record.metadata["source_records"]
    assert [p["post_id"] for p in posts] == ["post-3", "post-2", "post-1"]
    if change == "reverse":
        posts.reverse()
    elif change == "missing":
        posts.pop()
    elif change == "extra":
        posts.append(dict(posts[-1], post_id="post-4", source_id="raw-4"))
    elif change == "day":
        posts[1]["event_time"] = "2026-11-18T15:59:59Z"  # same ISO week, prior Taipei day
    elif change == "ordinal":
        record = _with_body(record, record.metadata["body"].replace("[2]", "[1]"))
    elif change == "prefix":
        posts[1]["post_id"] = "post-"
    record.metadata["community_theme"]["selected_post_count"] = len(posts)
    _check_cli(snapshots, capsys, record, valid=change == "none")


@pytest.mark.parametrize("substitute", [False, True])
def test_inline_marker_cannot_supply_a_formal_row(snapshots, capsys, substitute):
    marker = "[1] post_id=decoy | date=2026-11-19 | engagement=1 | "
    record = _digest(1, excerpt=QUOTE + " " + marker + QUOTE)
    if substitute:
        record.metadata["source_records"][0]["post_id"] = "decoy"
    _check_cli(snapshots, capsys, record, valid=not substitute)


@pytest.mark.parametrize("overflow", [False, True])
def test_post_cap_even_when_rows_and_counts_agree(snapshots, capsys, overflow):
    count = COMMUNITY_THEME_MAX_POSTS + 1
    record = _digest(count)
    posts = record.metadata["source_records"]
    assert len(posts) == COMMUNITY_THEME_MAX_POSTS
    if overflow:
        posts.append(dict(posts[-1], post_id="post-1", source_id="raw-1", engagement=1))
        record.metadata["community_theme"]["selected_post_count"] = count
        body = record.metadata["body"].replace(f"selected={count - 1}/", f"selected={count}/")
        record = _with_body(record, body + f"\n[{count}] post_id=post-1 | date=2026-11-19 | engagement=1 | {QUOTE}")
    _check_cli(snapshots, capsys, record, valid=not overflow)


def test_only_included_posts_count_after_body_limit(snapshots, capsys):
    count = COMMUNITY_THEME_MAX_POSTS
    record = _digest(count, title="題" * 120, excerpt=QUOTE.ljust(280, "文"), prefix="community-post-" + "a" * 32)
    included = len(record.metadata["source_records"])
    assert f"selected={count}/{count}" in record.metadata["body"]
    assert 0 < included < count
    assert record.metadata["community_theme"]["selected_post_count"] == included
    _check_cli(snapshots, capsys, record, valid=True)


@pytest.mark.parametrize("overflow", [False, True])
def test_first_row_clipped_to_body_budget(snapshots, capsys, overflow):
    record = _digest(2, excerpt=QUOTE + "文" * COMMUNITY_THEME_MAX_BODY_CHARS)
    body = record.metadata["body"]
    assert len(record.metadata["source_records"]) == 1
    assert len(body) < COMMUNITY_THEME_MAX_BODY_CHARS
    if overflow:
        record = _with_body(record, body.ljust(COMMUNITY_THEME_MAX_BODY_CHARS + 1, "文"))
    _check_cli(snapshots, capsys, record, valid=not overflow)
