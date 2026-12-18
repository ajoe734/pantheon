"""Check weekly digest header identity on re-enqueued collector records."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from acceptance import discovery_source_citations as probe
from acceptance.test_discovery_source_citations import PAPER, QUOTE, TENANT, snapshots  # noqa: F401
from acceptance.test_discovery_theme_post_identity import _check_cli, _digest, _with_body
from services.source_ingestion.connectors.collector_bundle import (
    COMMUNITY_THEME_MAX_BODY_CHARS,
    COMMUNITY_THEME_MAX_POSTS,
    community_theme_rows_from_ledger,
    community_theme_rows_to_records,
)


def _replace_first_line(record, old: str, new: str):
    lines = record.metadata["body"].split("\n")
    assert old in lines[0]
    lines[0] = lines[0].replace(old, new, 1)
    return _with_body(record, "\n".join(lines))


def _append_first_line(record, suffix: str):
    lines = record.metadata["body"].split("\n")
    lines[0] = lines[0] + suffix
    return _with_body(record, "\n".join(lines))


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "platform",
        "platform_prefix",
        "week",
        "week_start",
        "week_end",
        "timezone_header",
        "timezone_meta",
        "fuzzy_duplicate_segment",
        "extra_trailing_segment",
    ],
)
def test_header_identity_mismatch_with_fresh_digests(snapshots, capsys, change):
    record = _digest(2)
    if change == "platform":
        record = _replace_first_line(record, "platform=ptt", "platform=dcard")
    elif change == "platform_prefix":
        record = _replace_first_line(record, "platform=ptt", "platform=ptt2")
    elif change == "week":
        record = _replace_first_line(record, "week=2026-W47", "week=2026-W46")
    elif change == "week_start":
        record = _replace_first_line(record, "2026-11-16..2026-11-22", "2026-11-15..2026-11-22")
    elif change == "week_end":
        record = _replace_first_line(record, "2026-11-16..2026-11-22", "2026-11-16..2026-11-23")
    elif change == "timezone_header":
        record = _replace_first_line(record, "Asia/Taipei", "UTC")
    elif change == "timezone_meta":
        record.metadata["community_theme"]["timezone"] = "UTC"
    elif change == "fuzzy_duplicate_segment":
        record = _replace_first_line(record, "platform=ptt", "platform=dcard")
        record = _append_first_line(record, " | platform=ptt | week=2026-W47 (2026-11-16..2026-11-22 Asia/Taipei)")
    elif change == "extra_trailing_segment":
        record = _append_first_line(record, " | platform=dcard")
    _check_cli(snapshots, capsys, record, valid=change == "none")


@pytest.mark.parametrize("corrupt_header", [False, True])
def test_post_excerpt_header_marker_cannot_break_valid_or_mask_mismatch(snapshots, capsys, corrupt_header):
    excerpt = (
        QUOTE
        + " Weekly community theme digest | platform=ptt | week=2026-W47 (2026-11-16..2026-11-22 Asia/Taipei) | selected=1/1"
        + " Weekly community theme digest | platform=dcard | week=2026-W46 (2026-11-09..2026-11-15 UTC) | selected=9/9"
    )
    record = _digest(1, excerpt=excerpt)
    if corrupt_header:
        record = _replace_first_line(record, "platform=ptt", "platform=dcard")
    _check_cli(snapshots, capsys, record, valid=not corrupt_header)


@pytest.mark.parametrize("mode", ["body_limit", "first_row_clipped"])
@pytest.mark.parametrize("corrupt", [None, "platform", "timezone"])
def test_clipped_digests_preserve_pre_clip_selected_count_and_enforce_header(snapshots, capsys, mode, corrupt):
    if mode == "body_limit":
        count = COMMUNITY_THEME_MAX_POSTS
        record = _digest(count, title="題" * 120, excerpt=QUOTE.ljust(280, "文"), prefix="community-post-" + "a" * 32)
        included = len(record.metadata["source_records"])
        assert f"selected={count}/{count}" in record.metadata["body"]
        assert 0 < included < count
    else:
        record = _digest(2, excerpt=QUOTE + "文" * COMMUNITY_THEME_MAX_BODY_CHARS)
        assert "selected=2/2" in record.metadata["body"]
        assert len(record.metadata["source_records"]) == 1
    if corrupt == "platform":
        record = _replace_first_line(record, "platform=ptt", "platform=dcard")
        if len(record.metadata["body"]) > COMMUNITY_THEME_MAX_BODY_CHARS:
            record = _with_body(record, record.metadata["body"][:COMMUNITY_THEME_MAX_BODY_CHARS])
    elif corrupt == "timezone":
        record = _replace_first_line(record, "Asia/Taipei", "UTC")
    _check_cli(snapshots, capsys, record, valid=corrupt is None)


def test_cli_header_rejection_read_only_tenant_isolated_and_redacted(snapshots, capsys, tmp_path):
    ledger, queue, add = snapshots
    add(PAPER, "paper")
    tampered = _replace_first_line(_digest(1), "platform=ptt", "platform=dcard")
    add(tampered, "community_theme")

    from dataclasses import replace

    paper_b = replace(PAPER, metadata={**PAPER.metadata, "tenant_id": "tenant-b"})
    post_b = {
        "kind": "theme_post", "tenant_id": "tenant-b", "platform": "ptt",
        "week": "2026-W47", "day": "2026-11-19", "author": "hashed-b",
        "event_time": "2026-11-18T16:00:00Z", "available": "2026-11-23T01:00:00Z",
        "first_seen": "2026-11-23T01:00:00Z", "source_id": "raw-b",
        "post_id": "post-1", "engagement": 1, "excerpt": QUOTE, "title": "",
    }
    rows_b = community_theme_rows_from_ledger({"b": post_b}, now=datetime(2026, 11, 24, tzinfo=timezone.utc))
    theme_b, = community_theme_rows_to_records(rows_b, connector_id="social", collector_source_id="ptt")
    add(paper_b, "paper")
    add(theme_b, "community_theme")

    before = {p: p.read_bytes() for p in tmp_path.iterdir()}

    code_a = probe.main(["--ledger", str(ledger), "--queue", str(queue), "--tenant-id", TENANT, "--since", "100"])
    out_a = capsys.readouterr()
    assert out_a.err == ""
    assert code_a == 1
    assert all(secret not in out_a.out for secret in (QUOTE, "private", "post-1", "dcard", TENANT, "tenant-b"))
    report_a = json.loads(out_a.out)
    assert report_a["verdict"] == "failed"
    assert report_a["errors"] == {"invalid_weekly_theme": 1}
    assert report_a["missing_origins"] == ["community_theme"]
    assert report_a["origins"]["paper"]["verified_cards"] == 1
    assert report_a["origins"]["community_theme"]["verified_cards"] == 0

    code_b = probe.main(["--ledger", str(ledger), "--queue", str(queue), "--tenant-id", "tenant-b", "--since", "100"])
    out_b = capsys.readouterr()
    assert out_b.err == ""
    assert code_b == 0
    report_b = json.loads(out_b.out)
    assert report_b["verdict"] == "passed"
    assert report_b["errors"] == {}
    assert report_b["origins"]["paper"]["verified_cards"] == 1
    assert report_b["origins"]["community_theme"]["verified_cards"] == 1

    assert before == {p: p.read_bytes() for p in tmp_path.iterdir()}
