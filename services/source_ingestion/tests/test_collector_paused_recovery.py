"""Producer availability is a snapshot, not a synthetic empty ingest."""
import json

import pytest

from services.source_ingestion.connectors.collector_bundle import compute_bundle_sha256, source_offering
from services.source_ingestion.tests.test_collector_bundle_connector import make_bundle, adapter_for
from services.source_ingestion.tests.test_controller_worker import (
    _collector_actual, _collector_reconcile, COLLECTOR_CONNECTOR_ID,
)
from services.source_ingestion.controller_worker import select_collector_pull_connectors


@pytest.mark.parametrize("status,reason", [("paused", "http_429"), ("partial", "parse_failed: invalid numeric value '--'")])
def test_reasoned_state_skips_repeated_scheduled_runs_and_readmits_on_recovery(status, reason):
    actual = _collector_actual()
    item = actual["connectors"][0]
    doc = {"sources": {"source": {"offered": True, "status": status, "reason": reason}}}
    observation = source_offering(doc, "source")
    assert observation == {"offered": False, "collector_status": status, "reason": reason}
    for _ in range(1000):
        item["collector_offering"] = source_offering(doc, "source")
        assert item["collector_offering"] == observation
        assert select_collector_pull_connectors(actual, _collector_reconcile(COLLECTOR_CONNECTOR_ID)) == []
    doc["sources"]["source"].update(status="complete", reason=None)
    item["collector_offering"] = source_offering(doc, "source")
    assert select_collector_pull_connectors(actual, _collector_reconcile(COLLECTOR_CONNECTOR_ID)) == [COLLECTOR_CONNECTOR_ID]


@pytest.mark.parametrize("status", ["paused", "partial"])
def test_unexplained_or_unverified_state_still_runs_fail_closed(status):
    assert source_offering({"sources": {"source": {"offered": True, "status": status}}}, "source")["offered"] is True
    assert source_offering({"sources": {"source": {"status": status, "reason": "429"}}}, "source")["offered"] is None

@pytest.mark.parametrize("status", ["paused", "partial"])
@pytest.mark.parametrize("source_id", ["collector-gdelt", "collector-paper-arxiv",
                                      "collector-paper-openalex", "collector-papers"])
def test_empty_failure_does_not_hold_later_verified_run_forever(tmp_path, status, source_id):
    old, first, manifest = make_bundle(source_id=source_id, status=status)
    base = f"bundles/{first['source_id']}/{first['date']}/{first['run_id']}"
    manifest.update(items=[], bundle_sha256=compute_bundle_sha256([]), paused_reason="http_429")
    old[f"{base}/manifest.json"] = json.dumps(manifest).encode()
    old[f"{base}/items.jsonl"] = b""
    newer, second, _ = make_bundle(source_id=source_id, run_id="recovered", finished="2026-11-10T03:05:00Z")
    adapter = adapter_for({**old, **newer}, [first, second], tmp_path,
                          source_id=source_id, source_type="news", platform=None)
    result = adapter.pull()
    assert len(result.records) == 2
    assert result.next_cursor == "2026-11-10T03:05:00Z#recovered"
    assert result.complete and not result.paused_reasons


def _empty_hold(tmp_path, source_id, status, **fields):
    old, first, manifest = make_bundle(source_id=source_id, status=status)
    base = f"bundles/{first['source_id']}/{first['date']}/{first['run_id']}"
    manifest.update(items=[], bundle_sha256=compute_bundle_sha256([]), **fields)
    old[f"{base}/manifest.json"] = json.dumps(manifest).encode()
    old[f"{base}/items.jsonl"] = b""
    newer, second, _ = make_bundle(source_id=source_id, run_id="recovered", finished="2026-11-10T03:05:00Z")
    adapter = adapter_for({**old, **newer}, [first, second], tmp_path,
                          source_id=source_id, source_type="news", platform=None)
    return adapter.pull()


@pytest.mark.parametrize("source_id", ["collector-gdelt", "collector-papers", "collector-paper-arxiv",
                                      "collector-paper-openalex", "collector-macro-dbnomics"])
@pytest.mark.parametrize("status,fields", [
    ("partial", {"reason": "no_matching_records"}),
    ("partial", {"paused_reason": "gdelt_http_404"}),
    ("partial", {"paused_reason": "missing_export_404"}),
    ("paused", {"paused_reason": "auto_paused_after_2_consecutive_blocks"}),
    ("partial", {"reason": "parse_failed"}),
])
def test_nonmarket_failure_shapes_traverse(tmp_path, source_id, status, fields):
    result = _empty_hold(tmp_path, source_id, status, **fields)
    assert result.complete and len(result.records) == 2
    assert result.next_cursor == "2026-11-10T03:05:00Z#recovered"


@pytest.mark.parametrize("source_id", ["collector-gdelt", "collector-macro-dbnomics"])
def test_paused_without_reason_stays_barrier(tmp_path, source_id):
    result = _empty_hold(tmp_path, source_id, "paused")
    assert not result.complete and not result.records


def test_nonempty_partial_is_never_discarded_for_newer_run(tmp_path):
    old, first, _ = make_bundle(status="partial")
    newer, second, _ = make_bundle(run_id="recovered", finished="2026-11-10T03:05:00Z")
    result = adapter_for({**old, **newer}, [first, second], tmp_path).pull()
    assert not result.complete
    assert result.next_cursor.startswith("2026-11-10T02:05:00Z#run1")


@pytest.mark.parametrize(
    "doc",
    [
        {"sources": {"other-source": {"offered": True, "status": "complete"}}},
        {"sources": {}},
        {"sources": [{"source_id": "other-source", "offered": True, "status": "complete"}]},
    ],
)
def test_not_installed_source_is_not_offered_and_readmits_when_added(doc):
    actual = _collector_actual()
    item = actual["connectors"][0]
    observation = source_offering(doc, "source", has_consumed=False)
    assert observation == {"offered": False, "reason": "collector_source_not_installed"}
    for _ in range(5):
        item["collector_offering"] = source_offering(doc, "source", has_consumed=False)
        assert item["collector_offering"] == observation
        assert select_collector_pull_connectors(actual, _collector_reconcile(COLLECTOR_CONNECTOR_ID)) == []

    if isinstance(doc["sources"], list):
        added = {"sources": [*doc["sources"], {"source_id": "source", "offered": True, "status": "complete"}]}
    else:
        added = {"sources": {**doc["sources"], "source": {"offered": True, "status": "complete"}}}
    item["collector_offering"] = source_offering(added, "source", has_consumed=False)
    assert item["collector_offering"] == {"offered": True, "reason": None}
    assert select_collector_pull_connectors(actual, _collector_reconcile(COLLECTOR_CONNECTOR_ID)) == [COLLECTOR_CONNECTOR_ID]


@pytest.mark.parametrize(
    ("doc", "source_id", "has_consumed"),
    [
        ({"sources": {"other": {"offered": True, "status": "complete"}}}, "source", True),
        ({"sources": [{"source_id": "other", "offered": True, "status": "complete"}]}, "source", True),
        (None, "source", False),
        ({}, "source", False),
        ({"sources": None}, "source", False),
        ({"sources": "bad"}, "source", False),
        ({"sources": ["bad"]}, "source", False),
        ({"sources": {"other": "bad"}}, "source", False),
        ({"sources": {"source": {"status": "ok"}}}, "source", False),
        ({"sources": {"source": {}}}, "source", False),
        ({"sources": {"source": None}}, "source", False),
        ({"sources": {"source": {"offered": "yes"}}}, "source", False),
        ({"sources": {"other": {"offered": True}}}, "", False),
        ({"sources": {"other": {"offered": True}}}, "   ", False),
    ],
)
def test_not_installed_fail_closed_cases_stay_unverified(doc, source_id, has_consumed):
    assert source_offering(doc, source_id, has_consumed=has_consumed) == {
        "offered": None,
        "reason": "collector_offering_unverified",
    }
    if has_consumed:
        # Default omits has_consumed and remains fail-closed.
        assert source_offering(doc, source_id) == {
            "offered": None,
            "reason": "collector_offering_unverified",
        }
