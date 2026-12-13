"""TW-INDUSTRY-CLASSIFICATION-UNCHANGED-AND-SHORT-LIST-GUARD-20261211."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.knowledge.evidence import EvidenceBundleBuilder
from services.knowledge.evidence.repository import InMemoryEvidenceRepository
from services.source_ingestion import IngestManager
from services.source_ingestion.distillation_worker import DistillationJobQueue
from services.source_ingestion.market_data_storage import (
    INDUSTRY_LIST_REFUSED_CODE, IndustryClassificationListRefused, MarketDataStorageWriter,
    latest_stored_industry_codes)
from services.source_ingestion.pipeline import (
    persist_market_data_storage_refs, persist_source_evidence_refs, post_processing_typed_failure)
from services.source_ingestion.scheduler import ScheduledIngestResult
from services.source_ingestion.tests.test_taiwan_official_connectors import (
    _IND_TPEX, _IND_TWSE, _Clock, _industry_payload, _tree)

VENUES = ((_IND_TWSE, "TWSE", 1098), (_IND_TPEX, "TPEx", 900))


class _Harness:
    def __init__(self, tmp_path, monkeypatch):
        from services.source_ingestion.connectors import taiwan_official as tw

        self.clock = _Clock(tw, monkeypatch)
        self.writer = MarketDataStorageWriter(tmp_path / "store")
        self.root = tmp_path / "store"
        self.manager = IngestManager()
        self.repo = InMemoryEvidenceRepository()
        self.queue = DistillationJobQueue(tmp_path / "distill.sqlite")
        self.n = 0

    def run(self, cid, payload):
        from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
        from services.source_ingestion.connectors.base import SourceConnector
        from services.source_ingestion.persona_source_reconciler import chip_profile_provider
        from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

        adapter = chip_profile_provider(cid)
        connector = adapter.connector()
        if self.manager.get_connector(cid) is None:
            data = connector.to_dict()
            data["metadata"] = {**data.get("metadata", {}), "tenant_id": "tenant-ind"}
            connector = SourceConnector.from_dict(data)
            self.manager.register_connector(connector)
        fetch = dict(adapter.fetch_config())
        fetch["request"] = {**fetch["request"], "dataset": "tw_industry_classification",
                            "venues": TW_CHIP_REFRESH_PROFILES[cid]["venues"], "payload": payload}
        self.n += 1
        records = tuple(r for r in execute_provider_owned_adapter(
            connector=adapter.connector(), fetch=fetch, trace_id=f"t{self.n}"))
        records = tuple(_with_tenant(r, "tenant-ind") for r in records)
        run = self.manager.start_ingest_run(connector_id=cid, trace_id=f"t{self.n}", trigger_type="scheduled")
        result = ScheduledIngestResult(run=run, records=records, audit_actions=(), watermark=None)
        refs = persist_market_data_storage_refs(self.manager, self.writer, result)
        before = len(self.queue.list_all())
        evidence = persist_source_evidence_refs(
            self.manager, self.repo, EvidenceBundleBuilder(self.repo), self.queue, result, storage_refs=refs)
        return refs, evidence, len(self.queue.list_all()) - before


def _with_tenant(record, tenant):
    from dataclasses import replace
    return replace(record, metadata={**record.metadata, "tenant_id": tenant})


def test_unchanged_day_sends_nothing_to_evidence_or_distillation_and_changed_venue_sends_its_full_list(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch)
    for cid, venue, count in VENUES:
        refs, evidence, jobs = h.run(cid, _industry_payload(venue, count))
        assert len(evidence["evidence_item_ids"]) == count and jobs == count   # first collection: complete list
    files = _tree(h.root)
    items = len(h.repo.list_evidence_items())
    for cid, venue, count in VENUES:                                        # unchanged day, new report date
        h.clock.value = h.clock.value.replace(day=11)
        refs, evidence, jobs = h.run(cid, _industry_payload(venue, count, report="1151211"))
        assert refs["summary"]["unchanged_company_profile_venues"] == [venue.upper()]
        assert evidence["evidence_item_ids"] == [] and evidence["source_ids"] == [] and jobs == 0
    assert _tree(h.root) == files and len(h.repo.list_evidence_items()) == items
    # one venue changes, the other does not: only the changed venue's complete list is sent
    h.clock.value = h.clock.value.replace(day=12)
    changed = _industry_payload("TWSE", 1098, code_for=lambda i: "17" if i == 5 else f"{(i % 31) + 1:02d}")
    _, evidence, jobs = h.run(_IND_TWSE, changed)
    assert len(evidence["evidence_item_ids"]) == 1098 and jobs == 1098
    _, evidence, jobs = h.run(_IND_TPEX, _industry_payload("TPEx", 900))
    assert evidence["evidence_item_ids"] == [] and jobs == 0


@pytest.mark.parametrize("cid,venue,count", VENUES)
def test_short_or_empty_list_is_refused_with_its_own_reason_and_the_previous_list_stays_latest(tmp_path, monkeypatch, cid, venue, count):
    h = _Harness(tmp_path, monkeypatch)
    h.run(cid, _industry_payload(venue, count))
    files = _tree(h.root)
    stored = latest_stored_industry_codes(h.root, venue)
    h.clock.value = h.clock.value.replace(day=11)
    short = _industry_payload(venue, 598 if count == 1098 else 500)
    with pytest.raises(IndustryClassificationListRefused) as caught:
        h.run(cid, short)
    assert (caught.value.venue, caught.value.received, caught.value.stored) == (venue.upper(), len(short), count)
    typed = post_processing_typed_failure(caught.value, stage="market_storage")
    assert typed["code"] == INDUSTRY_LIST_REFUSED_CODE != "post_processing_failed"
    with pytest.raises(IndustryClassificationListRefused, match="empty"):
        h.run(cid, [])
    assert _tree(h.root) == files and latest_stored_industry_codes(h.root, venue) == stored   # nothing rewritten


@pytest.mark.parametrize("cid,venue,count", VENUES)
def test_threshold_boundary_and_legitimate_small_change_and_first_collection(tmp_path, monkeypatch, cid, venue, count):
    h = _Harness(tmp_path, monkeypatch)
    refs, _, _ = h.run(cid, _industry_payload(venue, 100))                  # nothing stored: not subject to the threshold
    assert refs["normalized_refs"][0]["row_count"] == 100
    h.clock.value = h.clock.value.replace(day=11)
    with pytest.raises(IndustryClassificationListRefused):
        h.run(cid, _industry_payload(venue, 97))                            # 97 < 98
    h.clock.value = h.clock.value.replace(day=12)
    refs, _, jobs = h.run(cid, _industry_payload(venue, 98, code_for=lambda i: "05"))   # 2 delisted, codes changed: stored whole
    assert refs["normalized_refs"][0]["row_count"] == 98 and jobs == 98
    assert len(latest_stored_industry_codes(h.root, venue)) == 98


def _run_job(rt, h, cid, venue, payload, *, fetch_error=None):
    """Drive the real IngestPipelineService.run_job with the provider adapter's rows (or a fetch failure)."""
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
    from services.source_ingestion.persona_source_reconciler import chip_profile_provider
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter
    from services.source_ingestion.scheduler import IngestBatch

    adapter = chip_profile_provider(cid)
    connector = adapter.connector()
    if rt.manager.get_connector(cid) is None:
        rt.manager.register_connector(connector)
    fetch = dict(adapter.fetch_config())
    fetch["request"] = {**fetch["request"], "dataset": "tw_industry_classification",
                        "venues": TW_CHIP_REFRESH_PROFILES[cid]["venues"], "payload": payload}

    def fetch_batch(_watermark):
        if fetch_error is not None:
            raise fetch_error
        return IngestBatch(records=tuple(execute_provider_owned_adapter(connector=connector, fetch=fetch, trace_id="t")))

    h.n += 1
    try:
        rt.pipeline.run_job(connector=connector, trace_id=f"rj{h.n}", trigger_type="scheduled", fetch_batch=fetch_batch)
    except Exception:  # noqa: BLE001 - the persisted receipt is what is asserted
        pass
    return [r for r in rt.store.list_receipts() if r.connector_id == cid][-1]


@pytest.mark.parametrize("cid,venue,count", VENUES)
def test_run_receipt_names_refused_venue_and_fetch_failure_is_not_misclassified(tmp_path, monkeypatch, cid, venue, count):
    from services.source_ingestion.runtime import create_runtime

    h = _Harness(tmp_path, monkeypatch)
    rt = create_runtime(data_dir=tmp_path / "rt")
    first = _run_job(rt, h, cid, venue, _industry_payload(venue, count))
    assert first.status == "completed"
    root = rt.market_data_storage_writer.root
    files, stored = _tree(root), latest_stored_industry_codes(root, venue)
    h.clock.value = h.clock.value.replace(day=11)
    # short list: receipt carries the typed code, venue, received and stored counts
    short = _industry_payload(venue, count // 2)
    receipt = _run_job(rt, h, cid, venue, short)
    failure = receipt.typed_failure
    assert receipt.status == "failed" and failure["code"] == INDUSTRY_LIST_REFUSED_CODE
    assert (failure["venue"], failure["received"], failure["stored"], failure["reason"]) == (
        venue.upper(), len(short), count, "short")
    # genuinely empty response: same typed code, not source_evidence_rejected
    receipt = _run_job(rt, h, cid, venue, [])
    assert receipt.status == "failed" and receipt.typed_failure["code"] == INDUSTRY_LIST_REFUSED_CODE
    assert receipt.typed_failure["reason"] == "empty" and venue.upper() in receipt.typed_failure["venue"]
    assert receipt.typed_failure["received"] == 0 and receipt.typed_failure["stored"] == count
    # non-empty source-evidence failures (unparseable body, oversized whole-market list) keep their own code
    from services.source_ingestion.scheduler import SourceEvidenceError
    for message in ("official body not parseable: html error page", "whole-market list exceeds max_records 3000"):
        receipt = _run_job(rt, h, cid, venue, [], fetch_error=SourceEvidenceError(message))
        assert receipt.typed_failure["code"] == "source_evidence_rejected"
        assert "reason" not in receipt.typed_failure
    # transport failure keeps its own retryable code
    receipt = _run_job(rt, h, cid, venue, [], fetch_error=TimeoutError("fixture timeout"))
    assert receipt.typed_failure["code"] == "network_transport_failure" and receipt.typed_failure["retryable"] is True
    assert _tree(root) == files and latest_stored_industry_codes(root, venue) == stored


def test_refused_industry_step_is_a_failure_in_refresh_outcome_summary_and_other_steps_are_unaffected():
    from scripts import tw_refresh_outcome_summary as summary
    import json, tempfile
    from pathlib import Path

    steps = {step: "success" for step in summary.STEP_PROFILES}
    industry = next(s for s, (_, files) in summary.STEP_PROFILES.items()
                    if any("industry" in c for c, _ in files))
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        for step, (_, files) in summary.STEP_PROFILES.items():
            for connector, filename in files:
                refused = "industry" in connector
                (out / filename).write_text(json.dumps(
                    {"status": "failed", "reason": INDUSTRY_LIST_REFUSED_CODE} if refused else {"status": "completed"}))
        steps[industry] = "failure"
        rows, failures = summary.evaluate(steps, out)
    refused = [r for r in rows if "industry" in r["name"]]
    assert refused and all(r["ok"] == "no" and INDUSTRY_LIST_REFUSED_CODE in r["reason"] for r in refused)
    assert any("industry" in f and INDUSTRY_LIST_REFUSED_CODE in f for f in failures)
    others = [r for r in rows if r["kind"] == "connector" and "industry" not in r["name"]]
    assert others and all(r["ok"] == "yes" for r in others)   # price/chip/broker connectors unaffected
