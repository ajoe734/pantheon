"""Offline only. Build the native owner tables and weekly handoff without a provider."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from acceptance import discovery_source_citations as probe
from services.source_ingestion.connectors.base import SourceRecord
from services.source_ingestion.connectors.collector_bundle import (
    community_theme_rows_from_ledger,
    community_theme_rows_to_records,
)
from services.source_ingestion.distillation_worker import DistillationJobQueue, source_version_digest
from services.source_ingestion.hypothesis_card import ExtractionLedger, stored_text

TENANT = "tenant-a"
QUOTE = "月營收持續增加的公司，未來一個月報酬較高。"
PAPER = SourceRecord("paper-1", "papers", "paper", "private title", "private ref",
                     metadata={"tenant_id": TENANT, "abstract": "摘要 " + QUOTE})


@pytest.fixture
def theme():
    return _theme("2026-11-18", "2026-11-18T09:00:00Z", "2026-11-18T09:05:00Z")


def _theme(day, event, available):
    post = {
        "kind": "theme_post", "tenant_id": TENANT, "platform": "ptt",
        "week": "2026-W47", "day": day, "author": "hashed",
        "available": available, "first_seen": available,
        "event_time": event, "source_id": "raw-post",
        "post_id": "post-1", "excerpt": QUOTE,
    }
    rows = community_theme_rows_from_ledger(
        {"post": post}, now=datetime(2026, 11, 24, tzinfo=timezone.utc),
    )
    record, = community_theme_rows_to_records(rows, connector_id="social", collector_source_id="ptt")
    return record


def _card(source, origin):
    start = stored_text(source.metadata).find(QUOTE)
    return {
        "origin": origin, "claim": "private claim", "mechanism": "underreaction",
        "signal_inputs": ["revenue"], "rule_sketch": "", "horizon": "1m", "universe": "TW",
        "direction": "long", "conditions": [], "testability": "testable",
        "cited_spans": [{"source_record_id": source.source_id, "start": start,
                         "end": start + len(QUOTE), "exact_text": QUOTE}],
    }


def _nested(card):
    observable = {"dataset": "prices", "field": "close"}
    for name in ("entry_idea", "screen_idea"):
        card[name] = {"statement": "idea", "signal_inputs": [observable],
                      "cited_spans": [card["cited_spans"][0].copy()]}
    card["predictions"] = [
        {"statement": "prediction", "observable": observable, "test_kind": "lead_lag",
         "expected_sign": "+", "window": {"before": 0, "after": 1},
         "cited_spans": [card["cited_spans"][0].copy()]} for _ in range(2)
    ]


def _write(path, sql, *args):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(sql, args)


@pytest.fixture
def snapshots(tmp_path):
    ledger_path = tmp_path / "cards ?.sqlite"
    queue_path = tmp_path / "queue #.sqlite"
    ledger = ExtractionLedger(ledger_path)
    queue = DistillationJobQueue(queue_path)

    def add(source, origin, *, card=None, at=100):
        job = queue.enqueue_source_record(source, enqueued_at=at)
        ledger.put_card(source.source_id, job.source_digest, card or _card(source, origin))
        return job

    return ledger_path, queue_path, add


@pytest.mark.parametrize("families", [(), ("news",), ("paper",), ("community_theme",)])
def test_both_origins_required(snapshots, theme, families):
    ledger, queue, add = snapshots
    for origin in families:
        source = {"news": replace(PAPER, source_type="news"), "paper": PAPER, "community_theme": theme}[origin]
        add(source, origin)
    result = probe.check(ledger, queue, TENANT)
    assert result["verdict"] == "failed"
    assert result["missing_origins"] == [o for o in probe.ORIGINS if o not in families]


def test_cli_native_versions_including_skipped_card_and_all_offsets(snapshots, theme, capsys, tmp_path):
    ledger, queue, add = snapshots
    card = _card(theme, "community_theme")
    _nested(card)
    card["predictions"][1]["cited_spans"][0].update(start=0, end=1)
    add(theme, "community_theme", card=card)
    add(PAPER, "paper")
    add(replace(PAPER, metadata={**PAPER.metadata, "abstract": QUOTE + " revised"}), "paper")
    _write(queue, "UPDATE distillation_outbox SET status='skipped', skip_reason='needs_data'")
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    assert probe.main(["--ledger", str(ledger), "--queue", str(queue), "--tenant-id", TENANT]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert all(value not in output.out for value in (QUOTE, "private", "paper-1", "post-1", TENANT))
    report = json.loads(output.out)
    assert report["verdict"] == "passed"
    assert report["origins"]["paper"]["verified_cards"] == 2
    assert report["origins"]["paper"]["original_offsets"] == 2
    assert report["origins"]["community_theme"] == {
        "cards": 1, "verified_cards": 1, "citations": 5, "original_offsets": 4,
        "reanchored": 1, "rejected": 0, "missing_text": 0,
    }
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir()}


@pytest.mark.parametrize("change,reason", [
    ("delete_outbox", "unbound_card"), ("delete_version", "missing_version"),
    ("pruned", "missing_version"), ("other_version", "digest_mismatch"),
    ("id", "source_mismatch"), ("type", "source_mismatch"), ("tenant", "tenant_mismatch"),
    ("wrong_key", "unbound_card"), ("malformed", "malformed_record"),
])
def test_broken_join_cannot_hide_behind_good_cards(snapshots, theme, change, reason):
    ledger, queue, add = snapshots
    add(theme, "community_theme")
    add(PAPER, "paper")
    other = replace(PAPER, metadata={**PAPER.metadata, "abstract": "摘要 " + QUOTE + " revised"})
    add(other, "paper")
    digest = source_version_digest(PAPER)
    if change == "delete_outbox":
        _write(queue, "DELETE FROM distillation_outbox WHERE source_digest=?", digest)
    elif change == "delete_version":
        _write(queue, "DELETE FROM distillation_source_versions WHERE source_digest=?", digest)
    elif change == "wrong_key":
        _write(ledger, "UPDATE cards SET digest='wrong' WHERE digest=?", digest)
    else:
        payload = {
            "pruned": '{"_pruned":true}', "malformed": "{private",
            "other_version": json.dumps(other.to_dict()),
            "id": json.dumps(dict(PAPER.to_dict(), source_id="different")),
            "type": json.dumps(dict(PAPER.to_dict(), source_type="news")),
            "tenant": json.dumps(dict(PAPER.to_dict(), metadata={"tenant_id": "tenant-b"})),
        }[change]
        _write(queue, "UPDATE distillation_source_versions SET payload_json=? WHERE source_digest=?", payload, digest)
    result = probe.check(ledger, queue, TENANT)
    assert result["verdict"] == "failed" and not result["missing_origins"]
    assert result["errors"] == {reason: 1}


@pytest.mark.parametrize("location", ["top", "screen_idea", "entry_idea", "prediction"])
@pytest.mark.parametrize("issue", ["wrong_source", "short_offset", "normalized_only", "absent"])
def test_no_dropping_bad_spans_or_echoing_exceptions(snapshots, theme, location, issue, capsys):
    ledger, queue, add = snapshots
    add(theme, "community_theme")
    card = _card(PAPER, "paper")
    _nested(card)
    group = card if location == "top" else card["predictions"][1] if location == "prediction" else card[location]
    span = group["cited_spans"][0]
    span.update({
        "wrong_source": {"source_record_id": "other"},
        "short_offset": {"start": 0, "end": 1, "exact_text": QUOTE[:3]},
        "normalized_only": {"exact_text": QUOTE.replace("，", ",")},
        "absent": {"exact_text": "private absent text"},
    }[issue])
    add(PAPER, "paper", card=card)
    assert probe.main(["--ledger", str(ledger), "--queue", str(queue), "--tenant-id", TENANT]) == 1
    output = capsys.readouterr()
    assert not output.err
    report = json.loads(output.out)
    assert "private" not in str(report) and QUOTE[:3] not in str(report)
    assert report["missing_origins"] == ["paper"]
    counts = report["origins"]["paper"]
    assert (counts["citations"], counts["rejected"], counts["original_offsets"]) == (5, 1, 4)


@pytest.mark.parametrize("issue", [
    "raw_post", "label_only", "wrong_week", "early", "foreign_id", "no_posts",
    "blank_source", "invalid_post", "future_post", "wrong_bounds", "changed_body", "wrong_ref",
])
def test_only_attributable_weekly_themes_count(snapshots, theme, issue):
    ledger, queue, add = snapshots
    add(PAPER, "paper")
    metadata = dict(theme.metadata)
    if issue == "raw_post":
        for key in ("kind", "origin", "record_kind"):
            del metadata[key]
    elif issue == "label_only":
        del metadata["community_theme"]
    elif issue == "wrong_week":
        metadata["community_theme"] = dict(metadata["community_theme"], iso_week="2026-W46")
    elif issue == "early":
        metadata["available_time"] = "2026-11-18T09:05:00Z"
    elif issue == "foreign_id":
        theme = replace(theme, source_id=theme.source_id.replace(TENANT, "tenant-b"))
    elif issue == "no_posts":
        metadata["source_records"] = []
    elif issue == "wrong_bounds":
        metadata["community_theme"] = dict(metadata["community_theme"], week_end="2026-11-15")
    elif issue == "changed_body":
        metadata["body"] += " revised"
    elif issue == "wrong_ref":
        theme = replace(theme, content_ref=theme.content_ref.replace("2026-W47", "2026-W46"))
    else:
        update = {
            "blank_source": {"source_id": " "},
            "invalid_post": {"post_id": True},
            "future_post": {"available_time": "2026-11-24T09:05:00Z"},
        }[issue]
        metadata["source_records"] = [{**metadata["source_records"][0], **update}]
    # Enqueue computes a valid source version digest even for inconsistent collector data.
    add(replace(theme, metadata=metadata), "community_theme")
    result = probe.check(ledger, queue, TENANT)
    assert result["verdict"] == "failed"
    assert result["missing_origins"] == ["community_theme"]
    assert result["errors"] == {"origin_mismatch" if issue == "raw_post" else "invalid_weekly_theme": 1}


@pytest.mark.parametrize("day,event,available,valid", [
    ("2026-11-15", "2026-11-15T15:59:59Z", "2026-11-18T09:05:00Z", False),
    ("2026-11-16", "2026-11-15T16:00:00Z", "2026-11-18T09:05:00Z", True),
    ("2026-11-18", "2026-11-18T09:05:01Z", "2026-11-18T09:05:00Z", False),
    ("2026-11-22", "2026-11-22T15:59:59Z", "2026-11-23T09:05:00Z", True),
    ("2026-11-23", "2026-11-22T16:00:00Z", "2026-11-22T16:00:00Z", False),
])
def test_weekly_post_event_window(snapshots, day, event, available, valid):
    ledger, queue, add = snapshots
    add(PAPER, "paper")
    add(_theme(day, event, available), "community_theme")
    result = probe.check(ledger, queue, TENANT)
    assert result["verdict"] == ("passed" if valid else "failed")
    assert result["errors"] == ({} if valid else {"invalid_weekly_theme": 1})


def test_pruned_history_fails_unless_outside_requested_window(snapshots, theme):
    ledger, queue, add = snapshots
    jobs = DistillationJobQueue(queue)
    old = add(replace(PAPER, source_id="old-paper"), "paper", at=98)
    jobs.mark_skipped(old.job_id, reason="needs_data", processed_at=99)
    current = add(PAPER, "paper", at=100)
    jobs.mark_skipped(current.job_id, reason="needs_data", processed_at=100)
    add(theme, "community_theme", at=100)
    assert jobs.prune(now=100 + 7 * 86400)["payloads"] == 1

    history = probe.check(ledger, queue, TENANT)
    assert history["verdict"] == "failed"
    assert history["errors"] == {"missing_version": 1}
    window = probe.check(ledger, queue, TENANT, since=100)
    assert window["verdict"] == "passed"
    assert window["origins"] == history["origins"]


def test_never_mix_tenants_or_reuse_an_older_card(snapshots, theme):
    ledger, queue, add = snapshots
    add(PAPER, "paper", at=99)
    add(replace(PAPER, metadata={**PAPER.metadata, "tenant_id": "tenant-b"}), "paper")
    add(theme, "community_theme")
    assert probe.check(ledger, queue, TENANT, since=100)["missing_origins"] == ["paper"]
    assert probe.check(ledger, queue, "tenant-b")["missing_origins"] == ["community_theme"]
    result = probe.check(ledger, queue, TENANT, since=99)
    assert result["verdict"] == "passed"
    assert result["origins"]["paper"]["cards"] == 1


@pytest.mark.parametrize("issue", ["book", "news", "no_text", "empty_spans", "unknown_key", "malformed"])
def test_invalid_or_unverifiable_paper(snapshots, theme, issue):
    ledger, queue, add = snapshots
    add(theme, "community_theme")
    card = _card(PAPER, "paper")
    source = PAPER
    if issue == "book":
        source = replace(PAPER, metadata={**PAPER.metadata, "record_kind": "book"})
    elif issue == "news":
        source = replace(PAPER, source_type="news")
    elif issue == "no_text":
        source = replace(PAPER, metadata={"tenant_id": TENANT})
    elif issue == "empty_spans":
        card["cited_spans"] = []
    elif issue == "unknown_key":
        card["extra"] = "private"
    add(source, "paper", card=card)
    if issue == "malformed":
        _write(ledger, "UPDATE cards SET card='private' WHERE source_id=?", PAPER.source_id)
    result = probe.check(ledger, queue, TENANT)
    assert result["verdict"] == "failed"
    assert result["missing_origins"] == ["paper"]
    if issue == "no_text":
        assert result["origins"]["paper"]["missing_text"] == 1
    else:
        assert result["errors"]


@pytest.mark.parametrize("issue", ["missing", "broken", "wal", "journal"])
def test_requires_standalone_snapshots_and_never_creates_input(snapshots, theme, issue):
    ledger, queue, add = snapshots
    add(PAPER, "paper")
    add(theme, "community_theme")
    if issue == "missing":
        ledger = ledger.with_name("absent.sqlite")
    elif issue == "broken":
        queue.write_bytes(b"private")
    else:
        queue.with_name(queue.name + "-" + issue).touch()
    result = probe.check(ledger, queue, TENANT)
    assert result["verdict"] == "failed"
    assert result["errors"] == {"snapshot_unavailable": 1}
    if issue == "missing":
        assert not ledger.exists()
