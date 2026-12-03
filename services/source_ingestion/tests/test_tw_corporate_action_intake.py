"""Verified bundles -> existing normalized writer + indexed official event reader."""
import copy
import hashlib
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.source_ingestion.connector_definitions import get_connector_definition
from services.source_ingestion.connectors import SourceConnector, SourceRecord
from services.source_ingestion.connectors.collector_bundle import (
    COLLECTOR_BUNDLE_ADAPTER_TOKEN,
    CollectorBundleAdapter,
    CollectorDelivery,
    LocalDirectoryBundleTransport,
    deferred_collector_acknowledgement,
)
from services.source_ingestion.corporate_action_reader import (
    CorporateActionUnavailable, persist_verified_actions, read_corporate_actions,
)
from services.source_ingestion.market_data_storage import MarketDataStorageWriter

REPO = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).parent / "fixtures/tw_corporate_action"
SOURCE = "collector-tw-corporate-actions"
sys.path.insert(0,str(REPO / "deploy/collector"))
from collector_stack.bundle import CollectedItem, BundleWriter
from collector_stack.config import load_collector_config
from collector_stack.real_parsers import parse_corporate_action_report, parse_twse_etf_split_announcement, finalize_corporate_action
from collector_stack.spiders import TwCorporateActionSpider
from collector_stack.fetchers import FixtureTransport
from collector_stack.runner import CollectorRunner
sys.path.remove(str(REPO / "deploy/collector"))


def official_items(stamp="2026-12-02T12:00:00Z"):
    """Compose the recorded report and archived notice without a live backfill."""
    raw = (FIXTURES / "twse-etf.json").read_bytes()
    proof = next(p for p in json.loads((FIXTURES / "provenance.json").read_text()) if p["path"] == "twse-etf.json")
    items = []
    for row in parse_corporate_action_report(json.loads(raw),venue="TWSE",report="etf"):
        symbol = row["symbol"]
        if symbol not in {"0050","00631L"}:
            continue
        row.update(parse_twse_etf_split_announcement((FIXTURES/f"twse-{symbol}-ann.html").read_text(),symbol))
        finalize_corporate_action(row)
        row.update(action_id=f"TWSE:{symbol}:split:{row['effective_date']}",trade_date=row["effective_date"],
                   exchange="TWSE",api_endpoint=proof["url"],response_sha256=hashlib.sha256(raw).hexdigest(),
                   provenance=[{"endpoint":proof["url"],"response_sha256":hashlib.sha256(raw).hexdigest()}])
        items.append(CollectedItem(item_id=row["action_id"],url=proof["url"],fetched_at=stamp,published_at=stamp,
                                   text="official ETF capital event",lang="zh-TW",hashed_author=None,
                                   raw_bytes=raw,raw_extension="json",extra_fields=row))
    return items


def write_and_pull(tmp_path, items, *, run_id="capital-official", seed_projection=True):
    host = tmp_path / "collector"
    config = load_collector_config(env={})
    BundleWriter(host).write_bundle(policy=config.get_source(SOURCE),run_id=run_id,items=items,
                                    started_at="2026-12-02T12:00:00Z",finished_at="2026-12-02T12:05:00Z")
    root = tmp_path / "market_data_store"
    adapter = CollectorBundleAdapter(connector_id=SOURCE,source_id=SOURCE,source_type="market",dataset="tw_corporate_action",
                                     attribution_required=True,transport=LocalDirectoryBundleTransport(host),raw_root=root)
    result = adapter.pull(trace_id="corporate-intake")
    MarketDataStorageWriter(root).write_run(result=SimpleNamespace(records=result.records,run=SimpleNamespace(ingest_run_id=run_id)),connector=adapter.connector())
    if seed_projection:
        # Explicit offline fixture seeding only. This does not stand in for the
        # production Source receipt/watermark commit hook, which is not wired.
        persist_verified_actions(root,[r.metadata["normalized_row"] for r in result.records
                                      if r.metadata["dataset"] == "tw_corporate_action"])
    return root,result


def test_registration_and_desired_intake():
    definition = get_connector_definition(SOURCE)
    assert definition.datasets == ("tw_corporate_action","tw_corporate_action_capture")
    desired = json.loads((REPO / "services/source_ingestion/default_desired_state.json").read_text())
    assert any(r["dataset"] == "tw_corporate_action" and SOURCE in r["connector_candidates"]
               for p in desired["personas"] for r in p["required_data_sources"])


def test_recorded_etf_bundle_intake_and_halt_only_window(tmp_path):
    root,result = write_and_pull(tmp_path,official_items())
    assert len(result.records) == 2
    stored = list((root/"normalized/tw_corporate_action").glob("date=*/*.jsonl"))
    assert len(stored) == 2
    read = read_corporate_actions(root,["0050.TWSE","00631L"],"2025-06-11","2026-03-31")
    assert {r["symbol"]:r["quantity_factor"] for r in read["actions"]} == {"0050":4,"00631L":22}
    assert all(r["response_sha256"] and r["bundle_run_id"] == "capital-official" for r in read["actions"])
    halt = read_corporate_actions(root,["0050"],"2025-06-11","2025-06-17")
    assert halt["halt_windows"] == [dict(action_id="TWSE:0050:split:2025-06-18",symbol="0050",venue="TWSE",halt_start="2025-06-11",resume_date="2025-06-18")]
    assert read_corporate_actions(root,["0050.TPEx"],"2025-06-11","2025-06-18")["actions"] == []


def test_correction_duplicate_replay_and_point_in_time(tmp_path):
    root,result = write_and_pull(tmp_path,official_items())
    rows = [r.metadata["normalized_row"] for r in result.records]
    persist_verified_actions(root,rows)
    observed_again = copy.deepcopy(rows[0])
    observed_again.update(available_time="2026-12-03T11:00:00Z",api_endpoint="https://www.twse.com.tw/rwd/zh/split/TWTCAU?startDate=20261127&endDate=20261203&response=json",bundle_run_id="later-observation")
    persist_verified_actions(root,[observed_again])  # changing query window is not a business correction
    revised = copy.deepcopy(rows[0])  # explicitly synthetic correction
    revised.update(available_time="2026-12-03T12:00:00Z",reference_price=47.17,price_factor=47.17/188.65)
    persist_verified_actions(root,[revised])
    persist_verified_actions(root,rows)  # old backfill must not overwrite the correction
    current = read_corporate_actions(root,["0050"],"2025-06-11","2025-06-18")["actions"][0]
    previous = read_corporate_actions(root,["0050"],"2025-06-11","2025-06-18",as_of="2026-12-02T13:00:00Z")["actions"][0]
    assert current["reference_price"] == 47.17 and previous["reference_price"] == 47.16
    assert current["supersedes_revision"] == previous["revision_id"]
    with sqlite3.connect(root/"normalized/tw_corporate_action/actions.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 3
    assert read_corporate_actions(root,["0050"],"2025-06-11","2025-06-18",as_of="2026-01-01T00:00:00Z")["actions"] == []


def test_missing_projection_and_non_capital_halts_never_invent_adjustments(tmp_path):
    with pytest.raises(CorporateActionUnavailable,match="not been ingested"):
        read_corporate_actions(tmp_path,["0050"],"2025-06-11","2025-06-18")
    root,_ = write_and_pull(tmp_path,official_items())
    for symbol,day in [("2317","2025-07-30"),("3665","2026-06-10")]:
        result = read_corporate_actions(root,[symbol],day,day)
        assert result["actions"] == result["halt_windows"] == []
        assert "absence_is_not_complete_coverage" in result["coverage"]


def test_reader_uses_symbol_indexes_without_enumerating_files(tmp_path,monkeypatch):
    root,_ = write_and_pull(tmp_path,official_items())
    def forbidden(*args,**kwargs):
        raise AssertionError("reader must not scan filesystem")
    monkeypatch.setattr(Path,"glob",forbidden)
    monkeypatch.setattr(Path,"rglob",forbidden)
    assert len(read_corporate_actions(root,["0050"],"2025-06-11","2025-06-18")["actions"]) == 1


def test_real_collector_valid_empty_day_is_a_complete_observation(tmp_path,monkeypatch):
    # Restrict report selection to one venue's real recorded empty table. The
    # preview tables are real captures and need no invented empty payload.
    report = next(r for r in TwCorporateActionSpider.REPORTS if r[:2] == ("TPEx","etf_split"))
    monkeypatch.setattr(TwCorporateActionSpider,"REPORTS",(report,))
    transport = FixtureTransport()
    transport.register(report[2],(FIXTURES/"tpex-etf-ref.json").read_bytes())
    transport.register("https://www.twse.com.tw/rwd/zh/split/TWTC9U",(FIXTURES/"twse-etf-ann.json").read_bytes())
    transport.register("https://www.twse.com.tw/rwd/zh/change/TWTB7U",(FIXTURES/"twse-par-preview.json").read_bytes())
    from collector_stack.privacy import AuthorHasher
    salt = tmp_path/"salt"
    salt.write_bytes(b"corporate-action-offline-test-salt-12345678901234567890")
    runner = CollectorRunner(load_collector_config(env={}),root_dir=tmp_path/"collector",hasher=AuthorHasher.from_file(salt),transport=transport)
    monkeypatch.setattr("time.sleep",lambda _:None)
    result = runner.run_source(SOURCE,run_id="empty-capture",allow_disabled=True,
                               started_at="2026-12-02T12:00:00Z",finished_at="2026-12-02T12:00:00Z",
                               collect_kwargs={"start_date":"2024-11-11","end_date":"2026-12-02"})
    assert result.status == "complete"
    root = tmp_path/"market_data_store"
    adapter = CollectorBundleAdapter(connector_id=SOURCE,source_id=SOURCE,source_type="market",dataset="tw_corporate_action",
                                     attribution_required=True,transport=LocalDirectoryBundleTransport(tmp_path/"collector"),raw_root=root)
    pulled = adapter.pull()
    MarketDataStorageWriter(root).write_run(result=SimpleNamespace(records=pulled.records,run=SimpleNamespace(ingest_run_id="empty-intake")),connector=adapter.connector())
    assert sum(r.metadata["dataset"] == "tw_corporate_action_capture" for r in pulled.records) == 3
    persist_verified_actions(root,[])  # explicit empty accepted-index fixture
    assert read_corporate_actions(root,["0050"],"2026-12-02","2026-12-02")["actions"] == []


def test_raw_verification_writer_and_ack_do_not_publish_before_accepted_commit(tmp_path):
    # Reproduce the independent finding: the collector can verify/cache rows
    # before any Source receipt, market writer, acknowledgement or watermark.
    host = tmp_path/"collector"
    root = tmp_path/"market_data_store"
    BundleWriter(host).write_bundle(policy=load_collector_config(env={}).get_source(SOURCE),run_id="precommit",
                                   items=official_items(),started_at="2026-12-02T12:00:00Z",finished_at="2026-12-02T12:05:00Z")
    adapter = CollectorBundleAdapter(connector_id=SOURCE,source_id=SOURCE,source_type="market",dataset="tw_corporate_action",
                                     attribution_required=True,transport=LocalDirectoryBundleTransport(tmp_path/"collector"),raw_root=root)
    with deferred_collector_acknowledgement():
        batch = adapter.pull()
    assert len(batch.records) == 2 and batch.delivery is not None
    assert not list(root.glob("normalized/*/date=*/*.jsonl"))
    def invisible():
        with pytest.raises(CorporateActionUnavailable):
            read_corporate_actions(root,["0050","00631L"],"2025-06-11","2026-03-31")
    invisible()  # uncommitted attempt / failure before acknowledgement
    MarketDataStorageWriter(root).write_run(result=SimpleNamespace(records=batch.records,run=SimpleNamespace(ingest_run_id="precommit")),connector=adapter.connector())
    invisible()  # successful run files still do not prove a completed receipt
    batch.delivery.acknowledge()
    invisible()  # acknowledgement still precedes the durable watermark/observed write
    # The admitted production hook will supply accepted rows here. Exercise the
    # existing index writer explicitly as a fixture, including replay behavior.
    rows = [r.metadata["normalized_row"] for r in batch.records]
    persist_verified_actions(root,rows)
    persist_verified_actions(root,rows)
    assert len(read_corporate_actions(root,["0050","00631L"],"2025-06-11","2026-03-31")["actions"]) == 2


def test_index_capacity_refusal_is_atomic(tmp_path,monkeypatch):
    from services.source_ingestion import corporate_action_reader as reader

    root,result = write_and_pull(tmp_path,official_items())
    changed = copy.deepcopy(result.records[0].metadata["normalized_row"])
    changed.update(available_time="2026-12-03T12:00:00Z",reference_price=47.17)
    monkeypatch.setattr(reader,"MAX_REVISIONS",2)
    with pytest.raises(CorporateActionUnavailable,match="cap reached"):
        persist_verified_actions(root,[changed])
    assert read_corporate_actions(root,["0050"],"2025-06-11","2025-06-18")["actions"][0]["reference_price"] == 47.16


def test_read_only_probe_requires_all_positive_instances(tmp_path,capsys):
    from services.source_ingestion.corporate_action_reader import main

    root,_ = write_and_pull(tmp_path,official_items())
    assert main(["--root",str(root)]) == 1  # no 6669 evidence yet
    rows = parse_corporate_action_report(json.loads((FIXTURES/"twse-dividend.json").read_bytes()),venue="TWSE",report="dividend")
    row = next(r for r in rows if r["symbol"] == "6669")
    detail = json.loads((FIXTURES/"twse-6669-detail.json").read_bytes())
    assert detail["data"][0][4] == "1,982.8 股"
    row.update(quantity_factor=2.9828,cash_dividend=0,ratio_as_published=detail["data"][0][4],
               action_id="TWSE:6669:stock_dividend:2026-09-02",available_time="2026-12-02T12:00:00Z",
               bundle_run_id="offline-probe-fixture",response_sha256=hashlib.sha256((FIXTURES/"twse-dividend.json").read_bytes()).hexdigest())
    finalize_corporate_action(row)
    persist_verified_actions(root,[row])
    path = root/"normalized/tw_corporate_action/actions.sqlite3"
    before = (path.stat().st_mtime_ns,path.stat().st_size)
    assert main(["--root",str(root)]) == 0
    assert before == (path.stat().st_mtime_ns,path.stat().st_size)
    output = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["passed"] for r in output] == [False,True]


def setup_corporate_action_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    items=None,
    *,
    run_id: str = "capital-pipeline",
    started_at: str = "2026-12-02T12:00:00Z",
    finished_at: str = "2026-12-02T12:05:00Z",
    host_dir: Path | None = None,
    data_dir: Path | None = None,
):
    from services.source_ingestion.connectors import collector_bundle as cb_mod
    from services.source_ingestion.runtime import create_runtime

    host = host_dir or (tmp_path / "collector")
    data = data_dir or (tmp_path / "data")
    config = load_collector_config(env={})
    BundleWriter(host).write_bundle(
        policy=config.get_source(SOURCE),
        run_id=run_id,
        items=official_items() if items is None else items,
        started_at=started_at,
        finished_at=finished_at,
    )
    status_path = host / "status.json"
    status_path.write_text(
        json.dumps(
            {
                "sources": {
                    SOURCE: {
                        "status": "complete",
                        "last_run_at": finished_at,
                        "last_run_id": run_id,
                        "cadence_seconds": 86400,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data))
    monkeypatch.setenv("SEARCH_INGEST_NOTIFY_URL", "")
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: LocalDirectoryBundleTransport(host))
    real_observed = cb_mod.observed_from_collector_status
    monkeypatch.setattr(
        cb_mod,
        "observed_from_collector_status",
        lambda *a, **kw: real_observed(*a, **{**kw, "now": datetime(2026, 12, 2, 13, tzinfo=timezone.utc)}),
    )
    runtime = create_runtime(data_dir=data)
    root = data / "market_data_store"
    adapter = CollectorBundleAdapter(
        connector_id=SOURCE,
        source_id=SOURCE,
        source_type="market",
        dataset="tw_corporate_action",
        attribution_required=True,
        raw_root=root,
        license_scope="collector_restricted",
        cadence_seconds=86400,
    )
    connector_data = adapter.connector().to_dict()
    connector_data["metadata"]["tenant_id"] = "tenant-ca"
    connector = SourceConnector.from_dict(connector_data)
    runtime.manager.register_connector(connector)
    runtime.connector_store.upsert_config(
        connector,
        {
            "mode": "provider_owned_adapter",
            "adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN,
            "adapter_config": {
                "source_id": SOURCE,
                "source_type": "market",
                "dataset": "tw_corporate_action",
                "attribution_required": True,
                "license_scope": "collector_restricted",
                "cadence_seconds": 86400,
            },
            "max_records": 1000,
        },
    )
    return runtime, connector, root, host


def test_b3_pipeline_publishes_index_at_committed_source_receipt_and_replays_cleanly(tmp_path, monkeypatch):
    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch)
    with pytest.raises(CorporateActionUnavailable, match="not been ingested"):
        read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")
    result, refs, _ = runtime.pipeline.run_job(
        connector=connector,
        trace_id="trace-b3-commit",
        trigger_type="scheduled",
        fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-b3-commit"),
    )
    assert result.run.status.value == "completed"
    assert runtime.store.get_receipt(result.run.ingest_run_id).status == "completed"
    assert runtime.store.get_watermark(connector.connector_id) is not None
    assert refs["market_snapshots"]["accepted_record_count"] == 0
    read = read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")
    assert {r["symbol"]: r["quantity_factor"] for r in read["actions"]} == {"0050": 4, "00631L": 22}
    # Second poll with no new bundle sees verified no_new_data and adds no duplicate revisions.
    second, _, _ = runtime.pipeline.run_job(
        connector=connector,
        trace_id="trace-b3-noop",
        trigger_type="scheduled",
        fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-b3-noop"),
    )
    assert second.run.status.value == "completed" and second.run.normalized_count == 0
    with sqlite3.connect(root / "normalized/tw_corporate_action/actions.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 2


@pytest.mark.parametrize("stage", ["market_storage", "source_evidence", "receipt_finalize", "delivery_acknowledgement"])
def test_b3_no_reader_visibility_before_source_commit_and_safe_retry(tmp_path, monkeypatch, stage):
    import services.source_ingestion.pipeline as pipe_mod
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch)
    if stage == "delivery_acknowledgement":
        orig_ack = CollectorBundleAdapter._acknowledge_boundary

        def fail_ack(self, bundle):
            raise OSError("fixture ack failure")

        monkeypatch.setattr(CollectorBundleAdapter, "_acknowledge_boundary", fail_ack)
    else:
        fn_name = {
            "market_storage": "persist_market_data_storage_refs",
            "source_evidence": "persist_source_evidence_refs",
            "receipt_finalize": "persist_ingest_receipt",
        }[stage]
        orig_fn = getattr(pipe_mod, fn_name)

        def fail_stage(*args, **kwargs):
            if stage != "receipt_finalize" or kwargs.get("status") is None:
                raise OSError(f"fixture {stage} failure")
            return orig_fn(*args, **kwargs)

        monkeypatch.setattr(pipe_mod, fn_name, fail_stage)

    with pytest.raises(OSError, match="fixture"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id=f"trace-fail-{stage}",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id=f"trace-fail-{stage}"),
        )
    assert runtime.store.list_receipts()[-1].status == "failed"
    assert runtime.store.get_watermark(connector.connector_id) is None
    with pytest.raises(CorporateActionUnavailable, match="not been ingested"):
        read_corporate_actions(root, ["0050", "00631L"], "2025-06-11", "2026-03-31")

    if stage == "delivery_acknowledgement":
        monkeypatch.setattr(CollectorBundleAdapter, "_acknowledge_boundary", orig_ack)
    else:
        monkeypatch.setattr(pipe_mod, fn_name, orig_fn)

    retry_runtime = create_runtime(data_dir=tmp_path / "data")
    retry_runtime._register_or_validate_connector(connector)
    recovered, _, _ = retry_runtime.pipeline.run_job(
        connector=connector,
        trace_id=f"trace-retry-{stage}",
        trigger_type="scheduled",
        fetch_batch=retry_runtime.pipeline.configured_fetch(connector.connector_id, trace_id=f"trace-retry-{stage}"),
    )
    assert recovered.run.status.value == "completed"
    assert retry_runtime.store.get_receipt(recovered.run.ingest_run_id).status == "completed"
    read = read_corporate_actions(root, ["0050", "00631L"], "2025-06-11", "2026-03-31")
    assert {r["symbol"]: r["quantity_factor"] for r in read["actions"]} == {"0050": 4, "00631L": 22}


@pytest.mark.parametrize("post_ack_stage", ["watermark", "observed_state", "corporate_action_index"])
def test_b3_post_ack_failure_hides_uncommitted_rows_and_retries_safely(tmp_path, monkeypatch, post_ack_stage):
    from services.source_ingestion import corporate_action_reader as reader_mod
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch)
    orig_update_wm = runtime.store.update_watermark
    orig_observed = runtime.record_run_observed_state

    if post_ack_stage == "watermark":
        def fail_wm(watermark):
            raise OSError("fixture post-ack watermark failure")

        monkeypatch.setattr(runtime.store, "update_watermark", fail_wm)
    elif post_ack_stage == "observed_state":
        def fail_obs(connector_id, *, run_status, **kwargs):
            if run_status == "completed":
                raise OSError("fixture post-ack observed failure")
            return orig_observed(connector_id, run_status=run_status, **kwargs)

        monkeypatch.setattr(runtime, "record_run_observed_state", fail_obs)
    else:
        monkeypatch.setattr(reader_mod, "MAX_REVISIONS", 1)

    expected_exc = CorporateActionUnavailable if post_ack_stage == "corporate_action_index" else OSError
    with pytest.raises(expected_exc):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id=f"trace-post-ack-{post_ack_stage}",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(
                connector.connector_id, trace_id=f"trace-post-ack-{post_ack_stage}"
            ),
        )
    # Delivery acknowledgement already ran before the failure.
    assert list((root / "raw").rglob("persisted_boundary.json"))
    failed_receipt = runtime.store.list_receipts()[-1]
    assert failed_receipt.status == "failed"
    assert failed_receipt.typed_failure["stage"] == post_ack_stage
    wm = runtime.store.get_watermark(connector.connector_id)
    assert wm is None or wm.value is None
    if post_ack_stage == "corporate_action_index":
        # Atomic SQLite refusal leaves zero visible actions (empty or uninitialized).
        try:
            assert read_corporate_actions(root, ["0050", "00631L"], "2025-06-11", "2026-03-31")["actions"] == []
        except CorporateActionUnavailable:
            pass
    else:
        with pytest.raises(CorporateActionUnavailable, match="not been ingested"):
            read_corporate_actions(root, ["0050", "00631L"], "2025-06-11", "2026-03-31")

    monkeypatch.setattr(runtime.store, "update_watermark", orig_update_wm)
    monkeypatch.setattr(runtime, "record_run_observed_state", orig_observed)
    monkeypatch.setattr(reader_mod, "MAX_REVISIONS", 100_000)

    retry_runtime = create_runtime(data_dir=tmp_path / "data")
    retry_runtime._register_or_validate_connector(connector)
    recovered, _, _ = retry_runtime.pipeline.run_job(
        connector=connector,
        trace_id=f"trace-post-ack-retry-{post_ack_stage}",
        trigger_type="scheduled",
        fetch_batch=retry_runtime.pipeline.configured_fetch(
            connector.connector_id, trace_id=f"trace-post-ack-retry-{post_ack_stage}"
        ),
    )
    assert recovered.run.status.value == "completed"
    assert retry_runtime.store.get_receipt(recovered.run.ingest_run_id).status == "completed"
    assert retry_runtime.store.get_watermark(connector.connector_id).value is not None
    read = read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")
    assert {r["symbol"]: r["quantity_factor"] for r in read["actions"]} == {"0050": 4, "00631L": 22}
    with sqlite3.connect(root / "normalized/tw_corporate_action/actions.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 2


def test_b3_valid_empty_capture_commits_empty_index_through_pipeline(tmp_path, monkeypatch):
    raw = (FIXTURES / "tpex-etf-ref.json").read_bytes()
    proof = next(p for p in json.loads((FIXTURES / "provenance.json").read_text()) if p["path"] == "tpex-etf-ref.json")
    capture = CollectedItem(
        item_id="capture-tpex-etf-empty",
        url=proof["url"],
        fetched_at="2026-12-02T12:00:00Z",
        published_at="2026-12-02T12:00:00Z",
        text="official empty capture",
        lang="zh-TW",
        hashed_author=None,
        raw_bytes=raw,
        raw_extension="json",
        extra_fields={
            "dataset": "tw_corporate_action_capture",
            "venue": "TPEx",
            "report": "etf_split",
            "trade_date": "2026-12-02",
            "exchange": "TPEx",
            "api_endpoint": proof["url"],
            "response_sha256": hashlib.sha256(raw).hexdigest(),
            "coverage_start": "2024-11-11",
            "coverage_end": "2026-12-02",
        },
    )
    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch, items=[capture])
    result, _, _ = runtime.pipeline.run_job(
        connector=connector,
        trace_id="trace-empty-capture",
        trigger_type="scheduled",
        fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-empty-capture"),
    )
    assert result.run.status.value == "completed"
    assert read_corporate_actions(root, ["0050"], "2026-12-02", "2026-12-02")["actions"] == []


def test_b2_run_file_writer_enforces_age_byte_count_caps_and_isolates_other_datasets(tmp_path, monkeypatch):
    from services.source_ingestion import market_data_storage as mds

    root, result = write_and_pull(tmp_path, official_items(), run_id="run-1")
    connector = SourceConnector(connector_id=SOURCE, source_type="market", provider="tw", license_scope="internal")
    writer = MarketDataStorageWriter(root)

    # Seed an unrelated dataset run file that must never be touched by corporate-action cleanup.
    other_rec = SourceRecord(
        source_id="other-2330",
        connector_id=SOURCE,
        source_type="market",
        title="daily",
        content_ref="ref-other",
        metadata={"dataset": "tw_index_daily", "trade_date": "2025-06-18", "event_time": "2025-06-18T05:30:00Z"},
    )
    writer.write_run(result=SimpleNamespace(records=[other_rec], run=SimpleNamespace(ingest_run_id="other-1")), connector=connector)
    other_norm = root / "normalized/tw_index_daily/date=2025-06-18/other-1.jsonl"
    assert other_norm.is_file()

    # Age-based cleanup (>90 days) removes old corporate-action run files without touching SQLite or other datasets.
    old_files = list(root.glob("normalized/tw_corporate_action/date=*/run-1.jsonl")) + list(
        root.glob(f"raw/{SOURCE}/tw_corporate_action/date=*/run-1.jsonl")
    )
    assert len(old_files) == 4
    ancient = time.time() - 120 * 86400
    for path in old_files:
        os.utime(path, (ancient, ancient))
    os.utime(other_norm, (ancient, ancient))
    writer.write_run(result=SimpleNamespace(records=result.records, run=SimpleNamespace(ingest_run_id="run-2")), connector=connector)
    assert all(not p.exists() for p in old_files)
    assert writer.corporate_action_run_file_cleanup["removed_files"] == 4
    assert other_norm.is_file()
    assert (root / "normalized/tw_corporate_action/actions.sqlite3").is_file()

    # Byte-cap cleanup prunes oldest unprotected run files while retaining the current run.
    single_run_bytes = writer.corporate_action_run_file_cleanup["retained_bytes"]
    monkeypatch.setattr(mds, "CORPORATE_ACTION_RUN_FILES_MAX_BYTES", single_run_bytes + 64)
    writer.write_run(result=SimpleNamespace(records=result.records, run=SimpleNamespace(ingest_run_id="run-3")), connector=connector)
    assert writer.corporate_action_run_file_cleanup["retained_bytes"] <= single_run_bytes + 64
    assert not list(root.glob("normalized/tw_corporate_action/date=*/run-2.jsonl"))
    assert len(list(root.glob("normalized/tw_corporate_action/date=*/run-3.jsonl"))) == 2

    # File-count cap cleanup enforces CORPORATE_ACTION_RUN_FILES_MAX_FILES.
    monkeypatch.setattr(mds, "CORPORATE_ACTION_RUN_FILES_MAX_BYTES", 128 * 1024 * 1024)
    monkeypatch.setattr(mds, "CORPORATE_ACTION_RUN_FILES_MAX_FILES", 4)
    writer.write_run(result=SimpleNamespace(records=result.records, run=SimpleNamespace(ingest_run_id="run-4")), connector=connector)
    assert writer.corporate_action_run_file_cleanup["retained_files"] == 4
    assert not list(root.glob("normalized/tw_corporate_action/date=*/run-3.jsonl"))

    # Fail-closed refusal when a single batch exceeds the byte cap: writes no partial files.
    monkeypatch.setattr(mds, "CORPORATE_ACTION_RUN_FILES_MAX_BYTES", 64)
    with pytest.raises(ValueError, match="corporate-action run-file byte cap exceeded"):
        writer.write_run(result=SimpleNamespace(records=result.records, run=SimpleNamespace(ingest_run_id="run-oversize")), connector=connector)
    assert not list(root.glob("normalized/tw_corporate_action/date=*/run-oversize.jsonl"))
    assert not list(root.glob(f"raw/{SOURCE}/tw_corporate_action/date=*/run-oversize.jsonl"))


def test_b2_pipeline_handles_pruned_historical_run_files_and_bounds_raw_bundle_cache(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import collector_bundle as cb_mod
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, host = setup_corporate_action_pipeline(
        tmp_path, monkeypatch, run_id="cap-run-1", started_at="2026-12-01T12:00:00Z", finished_at="2026-12-01T12:05:00Z"
    )
    first, _, _ = runtime.pipeline.run_job(
        connector=connector,
        trace_id="trace-b2-first",
        trigger_type="scheduled",
        fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-b2-first"),
    )
    assert first.run.status.value == "completed"
    # Simulate retention pruning of Run 1's normalized JSONL files while keeping SQLite history.
    for path in list(root.glob("normalized/tw_corporate_action/date=*/*.jsonl")):
        path.unlink()

    # Add two newer bundles and cap raw bundle cache to 2 bundles: oldest raw bundle is pruned while
    # the newest persisted boundary and active bundle are preserved, and pipeline handles pruned run files.
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES", 2)
    config = load_collector_config(env={})
    for idx, (day, stamp, finish) in enumerate(
        [
            ("2026-12-02", "2026-12-02T12:00:00Z", "2026-12-02T12:05:00Z"),
            ("2026-12-03", "2026-12-03T12:00:00Z", "2026-12-03T12:05:00Z"),
        ],
        start=2,
    ):
        BundleWriter(host).write_bundle(
            policy=config.get_source(SOURCE),
            run_id=f"cap-run-{idx}",
            items=official_items(stamp=stamp),
            started_at=stamp,
            finished_at=finish,
        )
        (host / "status.json").write_text(
            json.dumps({"sources": {SOURCE: {"status": "complete", "last_run_at": finish, "last_run_id": f"cap-run-{idx}", "cadence_seconds": 86400}}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            cb_mod,
            "observed_from_collector_status",
            lambda *a, _d=day, **kw: cb_mod.observed_from_collector_status.__wrapped__(*a, **kw)
            if hasattr(cb_mod.observed_from_collector_status, "__wrapped__")
            else {"health_state": "healthy", "reasons": (), "freshness": {"collector_last_run_at": finish}, "last_run": finish},
        )
        rt = create_runtime(data_dir=tmp_path / "data")
        rt._register_or_validate_connector(connector)
        res, _, _ = rt.pipeline.run_job(
            connector=connector,
            trace_id=f"trace-b2-{idx}",
            trigger_type="scheduled",
            fetch_batch=rt.pipeline.configured_fetch(connector.connector_id, trace_id=f"trace-b2-{idx}"),
        )
        assert res.run.status.value == "completed"
    bundle_dirs = list((root / f"raw/{SOURCE}/tw_corporate_action").glob("date=*/bundle-*"))
    assert len(bundle_dirs) <= 2
    assert len(read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")["actions"]) == 2


def test_b3_post_ack_failure_preserves_prior_watermark_and_hides_uncommitted_correction(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import collector_bundle as cb_mod
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, host = setup_corporate_action_pipeline(
        tmp_path,
        monkeypatch,
        items=official_items(stamp="2026-12-01T12:00:00Z"),
        run_id="corr-run-1",
        started_at="2026-12-01T12:00:00Z",
        finished_at="2026-12-01T12:05:00Z",
    )
    first, _, _ = runtime.pipeline.run_job(
        connector=connector,
        trace_id="trace-corr-1",
        trigger_type="scheduled",
        fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-corr-1"),
    )
    assert first.run.status.value == "completed"
    prior_wm = runtime.store.get_watermark(connector.connector_id)
    assert prior_wm is not None and prior_wm.value is not None

    # Publish a second bundle carrying a synthetic business correction for 0050.
    corrected_items = official_items(stamp="2026-12-02T12:00:00Z")
    revised_extra = dict(corrected_items[0].extra_fields)
    revised_extra.update(reference_price=47.17, price_factor=47.17 / 188.65)
    corrected_items[0] = CollectedItem(
        item_id=corrected_items[0].item_id,
        url=corrected_items[0].url,
        fetched_at="2026-12-02T12:00:00Z",
        published_at="2026-12-02T12:00:00Z",
        text=corrected_items[0].text,
        lang=corrected_items[0].lang,
        hashed_author=None,
        raw_bytes=corrected_items[0].raw_bytes,
        raw_extension=corrected_items[0].raw_extension,
        extra_fields=revised_extra,
    )
    BundleWriter(host).write_bundle(
        policy=load_collector_config(env={}).get_source(SOURCE),
        run_id="corr-run-2",
        items=corrected_items,
        started_at="2026-12-02T12:00:00Z",
        finished_at="2026-12-02T12:05:00Z",
    )
    (host / "status.json").write_text(
        json.dumps({"sources": {SOURCE: {"status": "complete", "last_run_at": "2026-12-02T12:05:00Z", "last_run_id": "corr-run-2", "cadence_seconds": 86400}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        cb_mod,
        "observed_from_collector_status",
        lambda *a, **kw: {"health_state": "healthy", "reasons": (), "freshness": {"collector_last_run_at": "2026-12-02T12:05:00Z"}, "last_run": "2026-12-02T12:05:00Z"},
    )

    # Inject post-ack observed_state failure on run 2: prior watermark and prior reader price must survive.
    orig_obs = runtime.record_run_observed_state
    monkeypatch.setattr(
        runtime,
        "record_run_observed_state",
        lambda cid, *, run_status, **kw: (_ for _ in ()).throw(OSError("post-ack fail"))
        if run_status == "completed"
        else orig_obs(cid, run_status=run_status, **kw),
    )
    with pytest.raises(OSError, match="post-ack fail"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id="trace-corr-2-fail",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-corr-2-fail"),
        )
    assert runtime.store.get_watermark(connector.connector_id) == prior_wm
    assert read_corporate_actions(root, ["0050.TWSE"], "2025-06-11", "2025-06-18")["actions"][0]["reference_price"] == 47.16

    # Safe retry commits the correction and preserves history.
    retry_rt = create_runtime(data_dir=tmp_path / "data")
    retry_rt._register_or_validate_connector(connector)
    recovered, _, _ = retry_rt.pipeline.run_job(
        connector=connector,
        trace_id="trace-corr-2-retry",
        trigger_type="scheduled",
        fetch_batch=retry_rt.pipeline.configured_fetch(connector.connector_id, trace_id="trace-corr-2-retry"),
    )
    assert recovered.run.status.value == "completed"
    assert read_corporate_actions(root, ["0050.TWSE"], "2025-06-11", "2025-06-18")["actions"][0]["reference_price"] == 47.17
    assert read_corporate_actions(root, ["0050.TWSE"], "2025-06-11", "2025-06-18", as_of="2026-12-01T13:00:00Z")["actions"][0]["reference_price"] == 47.16


def test_b3_unverified_inline_batch_never_publishes_corporate_action_index(tmp_path, monkeypatch):
    from services.source_ingestion.scheduler import IngestBatch

    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch)
    batch = runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-inline-seed")(None)
    # Strip CollectorDelivery to simulate an unverified inline submission.
    unverified = IngestBatch(records=batch.records, next_watermark=batch.next_watermark)
    result, _, _ = runtime.pipeline.run_job(
        connector=connector,
        trace_id="trace-unverified",
        trigger_type="manual",
        fetch_batch=lambda _wm: unverified,
    )
    assert result.run.status.value == "completed"
    with pytest.raises(CorporateActionUnavailable, match="not been ingested"):
        read_corporate_actions(root, ["0050.TWSE"], "2025-06-11", "2025-06-18")


def test_b1_twse_par_value_seven_rows_end_to_end_pipeline_and_reader(tmp_path, monkeypatch):
    from collector_stack.privacy import AuthorHasher
    from services.source_ingestion.connectors import collector_bundle as cb_mod
    from services.source_ingestion.runtime import create_runtime

    cases = [
        ("8476", "BF9D9A298D1D11EFAC832D9568472C08", 10.0, 5.0, 2.0, "2024-10-31", "2024-11-08", "2024-11-11", 58.80, 29.40),
        ("4763", "2D588C48527B11F0AC832D9568472C08", 10.0, 1.0, 10.0, "2025-06-19", "2025-06-27", "2025-06-30", 885.00, 88.50),
        ("6919", "C0BD2493555611F0AC832D9568472C08", 5.0, 0.5, 10.0, "2025-07-14", "2025-07-20", "2025-07-21", 1215.00, 121.50),
        ("2327", "802A52346DF311F0AC832D9568472C08", 10.0, 2.5, 4.0, "2025-08-14", "2025-08-22", "2025-08-25", 546.00, 136.50),
        ("8422", "A77058ADAE5711F0AC832D9568472C08", 10.0, 1.0, 10.0, "2025-11-06", "2025-11-14", "2025-11-17", 250.00, 25.00),
        ("7780", "0CD98E55E0AD11F0AC832D9568472C08", 10.0, 1.0, 10.0, "2026-01-09", "2026-01-17", "2026-01-19", 185.00, 18.50),
        ("6949", "A14AFFB3A5B611F19A80005056BE3760", 10.0, 0.5, 20.0, "2026-08-27", "2026-09-04", "2026-09-07", 1490.00, 74.50),
    ]
    par_report = next(r for r in TwCorporateActionSpider.REPORTS if r[:2] == ("TWSE", "par"))
    monkeypatch.setattr(TwCorporateActionSpider, "REPORTS", (par_report,))
    transport = FixtureTransport()
    par_url = TwCorporateActionSpider.report_url("TWSE", par_report[2], "2024-11-11", "2026-12-02")
    transport.register(par_url, (FIXTURES / "twse-par-ref.json").read_bytes())
    transport.register(
        "https://www.twse.com.tw/rwd/zh/split/TWTC9U?response=json",
        json.dumps({"stat": "OK", "fields": ["停止買賣日期", "恢復買賣日期", "ETF代號", "分割(反分割)比率"], "data": []}).encode(),
    )
    transport.register(
        "https://www.twse.com.tw/rwd/zh/change/TWTB7U?response=json",
        json.dumps({"stat": "OK", "fields": ["停止買賣日期", "股票代號", "名稱", "恢復買賣日期", "變更股票面額換股率"], "data": []}).encode(),
    )
    for symbol, detail_id, *_rest in cases:
        resume = _rest[5]
        transport.register(
            TwCorporateActionSpider.par_announcement_search_url(symbol, resume),
            (FIXTURES / f"twse-announcement-{symbol}.json").read_bytes(),
        )
        transport.register(
            TwCorporateActionSpider.par_announcement_detail_url(detail_id),
            (FIXTURES / f"twse-notice-{symbol}.json").read_bytes(),
        )

    host = tmp_path / "collector"
    data = tmp_path / "data"
    salt = tmp_path / "salt"
    salt.write_bytes(b"corporate-action-b1-e2e-test-salt-12345678901234567890")
    monkeypatch.setattr("time.sleep", lambda _: None)
    runner = CollectorRunner(load_collector_config(env={}), root_dir=host, hasher=AuthorHasher.from_file(salt), transport=transport)
    outcome = runner.run_source(
        SOURCE,
        run_id="b1-par-official",
        allow_disabled=True,
        started_at="2026-12-03T00:45:00Z",
        finished_at="2026-12-03T00:46:00Z",
        collect_kwargs={"start_date": "2024-11-11", "end_date": "2026-12-02"},
    )
    assert outcome.status == "complete"
    (host / "status.json").write_text(
        json.dumps({"sources": {SOURCE: {"status": "complete", "last_run_at": "2026-12-03T00:46:00Z", "last_run_id": "b1-par-official", "cadence_seconds": 86400}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data))
    monkeypatch.setenv("SEARCH_INGEST_NOTIFY_URL", "")
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: LocalDirectoryBundleTransport(host))
    real_observed = cb_mod.observed_from_collector_status
    monkeypatch.setattr(
        cb_mod,
        "observed_from_collector_status",
        lambda *a, **kw: real_observed(*a, **{**kw, "now": datetime(2026, 12, 3, 1, tzinfo=timezone.utc)}),
    )
    runtime = create_runtime(data_dir=data)
    root = data / "market_data_store"
    adapter = CollectorBundleAdapter(
        connector_id=SOURCE, source_id=SOURCE, source_type="market", dataset="tw_corporate_action",
        attribution_required=True, raw_root=root, license_scope="collector_restricted", cadence_seconds=86400,
    )
    connector_data = adapter.connector().to_dict()
    connector_data["metadata"]["tenant_id"] = "tenant-ca"
    connector = SourceConnector.from_dict(connector_data)
    runtime.manager.register_connector(connector)
    runtime.connector_store.upsert_config(
        connector,
        {
            "mode": "provider_owned_adapter",
            "adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN,
            "adapter_config": {
                "source_id": SOURCE,
                "source_type": "market",
                "dataset": "tw_corporate_action",
                "attribution_required": True,
                "license_scope": "collector_restricted",
                "cadence_seconds": 86400,
            },
            "max_records": 1000,
        },
    )
    result, _, _ = runtime.pipeline.run_job(
        connector=connector,
        trace_id="trace-b1-par",
        trigger_type="scheduled",
        fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-b1-par"),
    )
    assert result.run.status.value == "completed"

    symbols = [f"{c[0]}.TWSE" for c in cases]
    read = read_corporate_actions(root, symbols, "2024-10-31", "2026-09-07")
    by_sym = {r["symbol"]: r for r in read["actions"]}
    assert set(by_sym) == {c[0] for c in cases}
    for symbol, detail_id, old_par, new_par, qty, halt_start, halt_end, resume, prev_close, ref_price in cases:
        row = by_sym[symbol]
        assert row["old_par_value"] == pytest.approx(old_par)
        assert row["new_par_value"] == pytest.approx(new_par)
        assert row["quantity_factor"] == pytest.approx(qty)
        assert row["price_factor"] == pytest.approx(ref_price / prev_close)
        assert (row["halt_start"], row["halt_end_inclusive"], row["resume_date"]) == (halt_start, halt_end, resume)
        assert row["official_notice_id"] == detail_id
        assert row["adjustment_eligible"] is True
        assert len(row["provenance"]) == 3
        assert row["bundle_run_id"] == "b1-par-official"

    # Market stop (not register closure) explains pre-closure halt sessions.
    halt_8476 = read_corporate_actions(root, ["8476.TWSE"], "2024-10-31", "2024-11-01")
    assert halt_8476["halt_windows"] == [{"action_id": "TWSE:8476:par_value_change:2024-11-11", "symbol": "8476", "venue": "TWSE", "halt_start": "2024-10-31", "resume_date": "2024-11-11"}]
    halt_2327 = read_corporate_actions(root, ["2327.TWSE"], "2025-08-14", "2025-08-15")
    assert halt_2327["halt_windows"] == [{"action_id": "TWSE:2327:par_value_change:2025-08-25", "symbol": "2327", "venue": "TWSE", "halt_start": "2025-08-14", "resume_date": "2025-08-25"}]


def test_b3_crash_after_watermark_recovers_on_restart_and_no_new_data(tmp_path, monkeypatch):
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch)
    interrupted_run_id = {}

    def interrupt_before_index(**kwargs):
        run_id = kwargs["result"].run.ingest_run_id
        receipt = runtime.store.get_receipt(run_id)
        interrupted_run_id["id"] = run_id
        assert receipt is not None and receipt.status == "completed"
        assert receipt.evidence_refs["corporate_action_index"]["status"] == "pending"
        assert runtime.store.get_watermark(connector.connector_id) is not None
        assert list(root.glob("raw/**/persisted_boundary.json"))
        assert len(list(root.glob("normalized/tw_corporate_action/date=*/*.jsonl"))) == 2
        raise SystemExit("simulated crash before SQLite publication")

    monkeypatch.setattr(runtime.pipeline, "_publish_corporate_action_index", interrupt_before_index)
    with pytest.raises(SystemExit, match="simulated crash"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id="trace-crash-index",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-crash-index"),
        )
    with pytest.raises(CorporateActionUnavailable, match="not been ingested"):
        read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")

    # Restart recovers pending committed receipt idempotently; scheduled no_new_data pull stays clean.
    restarted = create_runtime(data_dir=tmp_path / "data")
    restarted._register_or_validate_connector(connector)
    assert restarted.store.get_receipt(interrupted_run_id["id"]).evidence_refs["corporate_action_index"]["status"] == "published"
    next_run, _, _ = restarted.pipeline.run_job(
        connector=connector,
        trace_id="trace-crash-restarted",
        trigger_type="scheduled",
        fetch_batch=restarted.pipeline.configured_fetch(connector.connector_id, trace_id="trace-crash-restarted"),
    )
    assert next_run.run.status.value == "completed" and next_run.run.normalized_count == 0
    read = read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")
    assert {r["symbol"]: r["quantity_factor"] for r in read["actions"]} == {"0050": 4, "00631L": 22}
    with sqlite3.connect(root / "normalized/tw_corporate_action/actions.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 2


def test_b3_crash_recovers_on_no_new_data_after_transient_startup_refusal(tmp_path, monkeypatch):
    from services.source_ingestion import corporate_action_reader as reader_mod
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch)
    interrupted_run_id = {}

    def interrupt_before_index(**kwargs):
        interrupted_run_id["id"] = kwargs["result"].run.ingest_run_id
        raise SystemExit("simulated crash before index")

    monkeypatch.setattr(runtime.pipeline, "_publish_corporate_action_index", interrupt_before_index)
    with pytest.raises(SystemExit, match="simulated crash"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id="trace-crash-transient-cap",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-crash-transient-cap"),
        )

    # Startup recovery fails closed under cap without blocking boot; receipt stays pending.
    monkeypatch.setattr(reader_mod, "MAX_REVISIONS", 1)
    restarted = create_runtime(data_dir=tmp_path / "data")
    restarted._register_or_validate_connector(connector)
    assert restarted.pipeline.corporate_action_recovery_error is not None
    assert restarted.store.get_receipt(interrupted_run_id["id"]).evidence_refs["corporate_action_index"]["status"] == "pending"

    # Once cap is lifted, the next scheduled no_new_data pull (0 rows) recovers the pending receipt.
    monkeypatch.setattr(reader_mod, "MAX_REVISIONS", 100_000)
    next_run, _, _ = restarted.pipeline.run_job(
        connector=connector,
        trace_id="trace-crash-no-new-data-recover",
        trigger_type="scheduled",
        fetch_batch=restarted.pipeline.configured_fetch(connector.connector_id, trace_id="trace-crash-no-new-data-recover"),
    )
    assert next_run.run.status.value == "completed" and next_run.run.normalized_count == 0
    assert restarted.pipeline.corporate_action_recovery_error is None
    assert restarted.store.get_receipt(interrupted_run_id["id"]).evidence_refs["corporate_action_index"]["status"] == "published"
    read = read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")
    assert {r["symbol"]: r["quantity_factor"] for r in read["actions"]} == {"0050": 4, "00631L": 22}
    with sqlite3.connect(root / "normalized/tw_corporate_action/actions.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 2


@pytest.mark.parametrize("crash_point", ["before_ack", "before_watermark"])
def test_b3_crash_before_watermark_preserves_precommit_invisibility_and_supersedes(tmp_path, monkeypatch, crash_point):
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch)
    orig_ack = CollectorBundleAdapter._acknowledge_boundary
    orig_update_wm = runtime.store.update_watermark

    if crash_point == "before_ack":
        monkeypatch.setattr(
            CollectorBundleAdapter,
            "_acknowledge_boundary",
            lambda self, bundle: (_ for _ in ()).throw(SystemExit("crash before ack")),
        )
    else:
        monkeypatch.setattr(
            runtime.store,
            "update_watermark",
            lambda wm: (_ for _ in ()).throw(SystemExit("crash before watermark")),
        )

    with pytest.raises(SystemExit, match="crash before"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id=f"trace-{crash_point}",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id=f"trace-{crash_point}"),
        )
    aborted_receipt = runtime.store.list_receipts(connector_id=SOURCE)[-1]
    assert aborted_receipt.status == "completed"
    assert runtime.store.get_watermark(connector.connector_id) is None

    monkeypatch.setattr(CollectorBundleAdapter, "_acknowledge_boundary", orig_ack)
    monkeypatch.setattr(runtime.store, "update_watermark", orig_update_wm)

    # Restart must NOT publish an uncommitted receipt that crashed before watermark commit.
    restarted = create_runtime(data_dir=tmp_path / "data")
    restarted._register_or_validate_connector(connector)
    with pytest.raises(CorporateActionUnavailable, match="not been ingested"):
        read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")

    # Next scheduled pull re-fetches, commits cleanly, and supersedes the aborted receipt.
    recovered, _, _ = restarted.pipeline.run_job(
        connector=connector,
        trace_id=f"trace-recover-{crash_point}",
        trigger_type="scheduled",
        fetch_batch=restarted.pipeline.configured_fetch(connector.connector_id, trace_id=f"trace-recover-{crash_point}"),
    )
    assert recovered.run.status.value == "completed" and recovered.run.normalized_count == 2
    assert restarted.store.get_receipt(aborted_receipt.ingest_run_id).evidence_refs["corporate_action_index"]["status"] == "superseded_uncommitted"
    assert restarted.store.get_receipt(recovered.run.ingest_run_id).evidence_refs["corporate_action_index"]["status"] == "published"
    read = read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")
    assert {r["symbol"]: r["quantity_factor"] for r in read["actions"]} == {"0050": 4, "00631L": 22}
    with sqlite3.connect(root / "normalized/tw_corporate_action/actions.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 2


def test_b3_crash_preserves_correction_history_empty_capture_and_b2_bounds(tmp_path, monkeypatch):
    from services.source_ingestion import corporate_action_reader as reader_mod
    from services.source_ingestion import market_data_storage as mds
    from services.source_ingestion.connectors import collector_bundle as cb_mod
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, host = setup_corporate_action_pipeline(
        tmp_path,
        monkeypatch,
        items=official_items(stamp="2026-12-01T12:00:00Z"),
        run_id="crash-corr-1",
        started_at="2026-12-01T12:00:00Z",
        finished_at="2026-12-01T12:05:00Z",
    )
    first, _, _ = runtime.pipeline.run_job(
        connector=connector,
        trace_id="trace-crash-corr-1",
        trigger_type="scheduled",
        fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-crash-corr-1"),
    )
    assert first.run.status.value == "completed"

    # Run 2 carries a business correction for 0050 and crashes before SQLite publication.
    corrected = official_items(stamp="2026-12-02T12:00:00Z")
    revised_extra = dict(corrected[0].extra_fields)
    revised_extra.update(reference_price=47.17, price_factor=47.17 / 188.65)
    corrected[0] = CollectedItem(
        item_id=corrected[0].item_id,
        url=corrected[0].url,
        fetched_at="2026-12-02T12:00:00Z",
        published_at="2026-12-02T12:00:00Z",
        text=corrected[0].text,
        lang=corrected[0].lang,
        hashed_author=None,
        raw_bytes=corrected[0].raw_bytes,
        raw_extension=corrected[0].raw_extension,
        extra_fields=revised_extra,
    )
    BundleWriter(host).write_bundle(
        policy=load_collector_config(env={}).get_source(SOURCE),
        run_id="crash-corr-2",
        items=corrected,
        started_at="2026-12-02T12:00:00Z",
        finished_at="2026-12-02T12:05:00Z",
    )
    (host / "status.json").write_text(
        json.dumps({"sources": {SOURCE: {"status": "complete", "last_run_at": "2026-12-02T12:05:00Z", "last_run_id": "crash-corr-2", "cadence_seconds": 86400}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        cb_mod,
        "observed_from_collector_status",
        lambda *a, **kw: {"health_state": "healthy", "reasons": (), "freshness": {"collector_last_run_at": "2026-12-02T12:05:00Z"}, "last_run": "2026-12-02T12:05:00Z"},
    )
    run2_id = {}
    monkeypatch.setattr(
        runtime.pipeline,
        "_publish_corporate_action_index",
        lambda **kw: (run2_id.__setitem__("id", kw["result"].run.ingest_run_id), (_ for _ in ()).throw(SystemExit("crash on corr-2"))),
    )
    with pytest.raises(SystemExit, match="crash on corr-2"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id="trace-crash-corr-2",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-crash-corr-2"),
        )
    assert read_corporate_actions(root, ["0050.TWSE"], "2025-06-11", "2025-06-18")["actions"][0]["reference_price"] == 47.16

    # Block startup recovery transiently; publish Run 3 (empty capture) under tight B2 cap so Run 2's
    # unpublished normalized files stay protected while old published files are pruned within cap.
    raw_empty = (FIXTURES / "tpex-etf-ref.json").read_bytes()
    proof_empty = next(p for p in json.loads((FIXTURES / "provenance.json").read_text()) if p["path"] == "tpex-etf-ref.json")
    capture = CollectedItem(
        item_id="capture-tpex-etf-after-corr",
        url=proof_empty["url"],
        fetched_at="2026-12-03T12:00:00Z",
        published_at="2026-12-03T12:00:00Z",
        text="official empty capture",
        lang="zh-TW",
        hashed_author=None,
        raw_bytes=raw_empty,
        raw_extension="json",
        extra_fields={
            "dataset": "tw_corporate_action_capture",
            "venue": "TPEx",
            "report": "etf_split",
            "trade_date": "2026-12-03",
            "exchange": "TPEx",
            "api_endpoint": proof_empty["url"],
            "response_sha256": hashlib.sha256(raw_empty).hexdigest(),
            "coverage_start": "2024-11-11",
            "coverage_end": "2026-12-03",
        },
    )
    BundleWriter(host).write_bundle(
        policy=load_collector_config(env={}).get_source(SOURCE),
        run_id="crash-corr-3",
        items=[capture],
        started_at="2026-12-03T12:00:00Z",
        finished_at="2026-12-03T12:05:00Z",
    )
    (host / "status.json").write_text(
        json.dumps({"sources": {SOURCE: {"status": "complete", "last_run_at": "2026-12-03T12:05:00Z", "last_run_id": "crash-corr-3", "cadence_seconds": 86400}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        cb_mod,
        "observed_from_collector_status",
        lambda *a, **kw: {"health_state": "healthy", "reasons": (), "freshness": {"collector_last_run_at": "2026-12-03T12:05:00Z"}, "last_run": "2026-12-03T12:05:00Z"},
    )
    monkeypatch.setattr(reader_mod, "MAX_REVISIONS", 2)
    restarted = create_runtime(data_dir=tmp_path / "data")
    restarted._register_or_validate_connector(connector)
    assert restarted.pipeline.corporate_action_recovery_error is not None

    # Lift cap and enforce tight B2 file cap (4 files: 2 protected Run 2 norm + 2 current Run 3 raw/norm).
    monkeypatch.setattr(reader_mod, "MAX_REVISIONS", 100_000)
    monkeypatch.setattr(mds, "CORPORATE_ACTION_RUN_FILES_MAX_FILES", 4)
    run3, _, _ = restarted.pipeline.run_job(
        connector=connector,
        trace_id="trace-crash-corr-3",
        trigger_type="scheduled",
        fetch_batch=restarted.pipeline.configured_fetch(connector.connector_id, trace_id="trace-crash-corr-3"),
    )
    assert run3.run.status.value == "completed"
    assert restarted.market_data_storage_writer.corporate_action_run_file_cleanup["retained_files"] <= 4
    assert restarted.store.get_receipt(run2_id["id"]).evidence_refs["corporate_action_index"]["status"] == "published"
    assert read_corporate_actions(root, ["0050.TWSE"], "2025-06-11", "2025-06-18")["actions"][0]["reference_price"] == 47.17
    assert read_corporate_actions(root, ["0050.TWSE"], "2025-06-11", "2025-06-18", as_of="2026-12-01T13:00:00Z")["actions"][0]["reference_price"] == 47.16


def test_b3_crash_after_sqlite_commit_before_receipt_mark_is_idempotent(tmp_path, monkeypatch):
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch)
    monkeypatch.setattr(
        runtime.pipeline,
        "_mark_corporate_action_receipt_status",
        lambda receipt, status: (_ for _ in ()).throw(SystemExit("crash after sqlite commit")),
    )
    with pytest.raises(SystemExit, match="crash after sqlite commit"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id="trace-crash-after-sqlite",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-crash-after-sqlite"),
        )
    receipt_before = runtime.store.list_receipts(connector_id=SOURCE)[-1]
    assert receipt_before.evidence_refs["corporate_action_index"]["status"] == "pending"

    restarted = create_runtime(data_dir=tmp_path / "data")
    restarted._register_or_validate_connector(connector)
    assert restarted.store.get_receipt(receipt_before.ingest_run_id).evidence_refs["corporate_action_index"]["status"] == "published"
    with sqlite3.connect(root / "normalized/tw_corporate_action/actions.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 2


def test_b3_crash_on_empty_capture_recovers_empty_index_on_restart_and_no_new_data(tmp_path, monkeypatch):
    from services.source_ingestion.runtime import create_runtime

    raw = (FIXTURES / "tpex-etf-ref.json").read_bytes()
    proof = next(p for p in json.loads((FIXTURES / "provenance.json").read_text()) if p["path"] == "tpex-etf-ref.json")
    capture = CollectedItem(
        item_id="capture-tpex-etf-crash",
        url=proof["url"],
        fetched_at="2026-12-02T12:00:00Z",
        published_at="2026-12-02T12:00:00Z",
        text="official empty capture",
        lang="zh-TW",
        hashed_author=None,
        raw_bytes=raw,
        raw_extension="json",
        extra_fields={
            "dataset": "tw_corporate_action_capture",
            "venue": "TPEx",
            "report": "etf_split",
            "trade_date": "2026-12-02",
            "exchange": "TPEx",
            "api_endpoint": proof["url"],
            "response_sha256": hashlib.sha256(raw).hexdigest(),
            "coverage_start": "2024-11-11",
            "coverage_end": "2026-12-02",
        },
    )
    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch, items=[capture])
    monkeypatch.setattr(
        runtime.pipeline,
        "_publish_corporate_action_index",
        lambda **kw: (_ for _ in ()).throw(SystemExit("crash on empty capture")),
    )
    with pytest.raises(SystemExit, match="crash on empty capture"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id="trace-empty-crash",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-empty-crash"),
        )
    with pytest.raises(CorporateActionUnavailable, match="not been ingested"):
        read_corporate_actions(root, ["0050"], "2026-12-02", "2026-12-02")

    restarted = create_runtime(data_dir=tmp_path / "data")
    restarted._register_or_validate_connector(connector)
    next_run, _, _ = restarted.pipeline.run_job(
        connector=connector,
        trace_id="trace-empty-restarted",
        trigger_type="scheduled",
        fetch_batch=restarted.pipeline.configured_fetch(connector.connector_id, trace_id="trace-empty-restarted"),
    )
    assert next_run.run.status.value == "completed" and next_run.run.normalized_count == 0
    assert read_corporate_actions(root, ["0050"], "2026-12-02", "2026-12-02")["actions"] == []


def test_b3_crash_recovery_fails_closed_if_pending_normalized_file_missing(tmp_path, monkeypatch):
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch)
    monkeypatch.setattr(
        runtime.pipeline,
        "_publish_corporate_action_index",
        lambda **kw: (_ for _ in ()).throw(SystemExit("crash before index")),
    )
    with pytest.raises(SystemExit, match="crash before index"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id="trace-missing-norm-crash",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-missing-norm-crash"),
        )
    pending_receipt = runtime.store.list_receipts(connector_id=SOURCE)[-1]
    # Delete one pending normalized run file to simulate corruption/loss before recovery.
    sorted(root.glob("normalized/tw_corporate_action/date=*/*.jsonl"))[0].unlink()

    restarted = create_runtime(data_dir=tmp_path / "data")
    restarted._register_or_validate_connector(connector)
    assert restarted.pipeline.corporate_action_recovery_error is not None
    assert restarted.store.get_receipt(pending_receipt.ingest_run_id).evidence_refs["corporate_action_index"]["status"] == "pending"
    with pytest.raises(CorporateActionUnavailable, match="missing"):
        restarted.pipeline.run_job(
            connector=connector,
            trace_id="trace-missing-norm-fail-closed",
            trigger_type="scheduled",
            fetch_batch=restarted.pipeline.configured_fetch(connector.connector_id, trace_id="trace-missing-norm-fail-closed"),
        )
    assert restarted.store.get_receipt(pending_receipt.ingest_run_id).evidence_refs["corporate_action_index"]["status"] == "pending"
    with pytest.raises(CorporateActionUnavailable, match="not been ingested"):
        read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")


@pytest.mark.parametrize("recovery_mode", ["retry", "restart"])
def test_b3_post_sqlite_publication_mark_failure_preserves_source_and_recovers(tmp_path, monkeypatch, recovery_mode):
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch)
    real_upsert = runtime.store.upsert_receipt
    failed: list[str] = []

    def fail_publication_mark_once(receipt):
        state = receipt.evidence_refs.get("corporate_action_index", {})
        if state.get("status") == "published" and not failed:
            failed.append(receipt.ingest_run_id)
            raise OSError("simulated publication receipt journal write failure")
        return real_upsert(receipt)

    monkeypatch.setattr(runtime.store, "upsert_receipt", fail_publication_mark_once)
    with pytest.raises(OSError, match="publication receipt journal"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id=f"trace-pub-mark-{recovery_mode}",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id=f"trace-pub-mark-{recovery_mode}"),
        )

    assert len(failed) == 1
    run_id = failed[0]
    receipt = runtime.store.get_receipt(run_id)
    wm = runtime.store.get_watermark(connector.connector_id)
    assert receipt is not None and receipt.status == "completed" and receipt.typed_failure is None
    assert receipt.evidence_refs["corporate_action_index"]["status"] == "pending"
    assert wm is not None and wm.value == receipt.watermark and wm.last_ingest_run_id == run_id
    assert runtime.pipeline.corporate_action_recovery_error and "OSError" in runtime.pipeline.corporate_action_recovery_error
    read = read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")
    assert {r["symbol"]: r["quantity_factor"] for r in read["actions"]} == {"0050": 4, "00631L": 22}

    monkeypatch.setattr(runtime.store, "upsert_receipt", real_upsert)
    if recovery_mode == "retry":
        next_run, _, _ = runtime.pipeline.run_job(
            connector=connector,
            trace_id="trace-pub-mark-retry",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-pub-mark-retry"),
        )
        assert next_run.run.status.value == "completed" and next_run.run.normalized_count == 0
        target_rt = runtime
    else:
        restarted = create_runtime(data_dir=tmp_path / "data")
        restarted._register_or_validate_connector(connector)
        assert restarted.store.get_receipt(run_id).evidence_refs["corporate_action_index"]["status"] == "published"
        next_run, _, _ = restarted.pipeline.run_job(
            connector=connector,
            trace_id="trace-pub-mark-restarted",
            trigger_type="scheduled",
            fetch_batch=restarted.pipeline.configured_fetch(connector.connector_id, trace_id="trace-pub-mark-restarted"),
        )
        assert next_run.run.status.value == "completed" and next_run.run.normalized_count == 0
        target_rt = restarted

    assert target_rt.pipeline.corporate_action_recovery_error is None
    final_receipt = target_rt.store.get_receipt(run_id)
    assert final_receipt is not None and final_receipt.status == "completed"
    assert final_receipt.evidence_refs["corporate_action_index"]["status"] == "published"
    assert target_rt.store.get_watermark(connector.connector_id).value == wm.value
    with sqlite3.connect(root / "normalized/tw_corporate_action/actions.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 2


@pytest.mark.parametrize("recovery_mode", ["retry", "restart"])
def test_b3_post_sqlite_publication_mark_failure_on_correction_preserves_history_and_recovers(
    tmp_path, monkeypatch, recovery_mode
):
    from services.source_ingestion.connectors import collector_bundle as cb_mod
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, host = setup_corporate_action_pipeline(
        tmp_path,
        monkeypatch,
        items=official_items(stamp="2026-12-01T12:00:00Z"),
        run_id="pubmark-corr-1",
        started_at="2026-12-01T12:00:00Z",
        finished_at="2026-12-01T12:05:00Z",
    )
    first, _, _ = runtime.pipeline.run_job(
        connector=connector,
        trace_id="trace-pubmark-corr-1",
        trigger_type="scheduled",
        fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-pubmark-corr-1"),
    )
    assert first.run.status.value == "completed"
    wm1 = runtime.store.get_watermark(connector.connector_id)
    assert wm1 is not None and wm1.value is not None

    corrected = official_items(stamp="2026-12-02T12:00:00Z")
    revised_extra = dict(corrected[0].extra_fields)
    revised_extra.update(reference_price=47.17, price_factor=47.17 / 188.65)
    corrected[0] = CollectedItem(
        item_id=corrected[0].item_id,
        url=corrected[0].url,
        fetched_at="2026-12-02T12:00:00Z",
        published_at="2026-12-02T12:00:00Z",
        text=corrected[0].text,
        lang=corrected[0].lang,
        hashed_author=None,
        raw_bytes=corrected[0].raw_bytes,
        raw_extension=corrected[0].raw_extension,
        extra_fields=revised_extra,
    )
    BundleWriter(host).write_bundle(
        policy=load_collector_config(env={}).get_source(SOURCE),
        run_id="pubmark-corr-2",
        items=corrected,
        started_at="2026-12-02T12:00:00Z",
        finished_at="2026-12-02T12:05:00Z",
    )
    (host / "status.json").write_text(
        json.dumps({"sources": {SOURCE: {"status": "complete", "last_run_at": "2026-12-02T12:05:00Z", "last_run_id": "pubmark-corr-2", "cadence_seconds": 86400}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        cb_mod,
        "observed_from_collector_status",
        lambda *a, **kw: {"health_state": "healthy", "reasons": (), "freshness": {"collector_last_run_at": "2026-12-02T12:05:00Z"}, "last_run": "2026-12-02T12:05:00Z"},
    )

    real_upsert = runtime.store.upsert_receipt
    failed: list[str] = []

    def fail_corr_mark_once(receipt):
        state = receipt.evidence_refs.get("corporate_action_index", {})
        if state.get("status") == "published" and not failed:
            failed.append(receipt.ingest_run_id)
            raise OSError("simulated correction publication mark failure")
        return real_upsert(receipt)

    monkeypatch.setattr(runtime.store, "upsert_receipt", fail_corr_mark_once)
    with pytest.raises(OSError, match="correction publication mark failure"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id=f"trace-pubmark-corr-2-{recovery_mode}",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id=f"trace-pubmark-corr-2-{recovery_mode}"),
        )

    assert len(failed) == 1
    run2_id = failed[0]
    receipt2 = runtime.store.get_receipt(run2_id)
    wm2 = runtime.store.get_watermark(connector.connector_id)
    assert receipt2 is not None and receipt2.status == "completed" and receipt2.typed_failure is None
    assert receipt2.evidence_refs["corporate_action_index"]["status"] == "pending"
    assert wm2 is not None and wm2.value == receipt2.watermark and wm2.value != wm1.value
    assert read_corporate_actions(root, ["0050.TWSE"], "2025-06-11", "2025-06-18")["actions"][0]["reference_price"] == 47.17
    assert read_corporate_actions(root, ["0050.TWSE"], "2025-06-11", "2025-06-18", as_of="2026-12-01T13:00:00Z")["actions"][0]["reference_price"] == 47.16

    monkeypatch.setattr(runtime.store, "upsert_receipt", real_upsert)
    if recovery_mode == "retry":
        next_run, _, _ = runtime.pipeline.run_job(
            connector=connector,
            trace_id="trace-pubmark-corr-retry",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-pubmark-corr-retry"),
        )
        assert next_run.run.status.value == "completed" and next_run.run.normalized_count == 0
        target_rt = runtime
    else:
        restarted = create_runtime(data_dir=tmp_path / "data")
        restarted._register_or_validate_connector(connector)
        assert restarted.store.get_receipt(run2_id).evidence_refs["corporate_action_index"]["status"] == "published"
        next_run, _, _ = restarted.pipeline.run_job(
            connector=connector,
            trace_id="trace-pubmark-corr-restarted",
            trigger_type="scheduled",
            fetch_batch=restarted.pipeline.configured_fetch(connector.connector_id, trace_id="trace-pubmark-corr-restarted"),
        )
        assert next_run.run.status.value == "completed" and next_run.run.normalized_count == 0
        target_rt = restarted

    assert target_rt.pipeline.corporate_action_recovery_error is None
    assert target_rt.store.get_receipt(run2_id).evidence_refs["corporate_action_index"]["status"] == "published"
    assert target_rt.store.get_watermark(connector.connector_id).value == wm2.value
    assert read_corporate_actions(root, ["0050.TWSE"], "2025-06-11", "2025-06-18")["actions"][0]["reference_price"] == 47.17
    assert read_corporate_actions(root, ["0050.TWSE"], "2025-06-11", "2025-06-18", as_of="2026-12-01T13:00:00Z")["actions"][0]["reference_price"] == 47.16
    with sqlite3.connect(root / "normalized/tw_corporate_action/actions.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 3


def test_b3_post_sqlite_publication_mark_failure_on_empty_capture_preserves_and_recovers(tmp_path, monkeypatch):
    from services.source_ingestion.runtime import create_runtime

    raw = (FIXTURES / "tpex-etf-ref.json").read_bytes()
    proof = next(p for p in json.loads((FIXTURES / "provenance.json").read_text()) if p["path"] == "tpex-etf-ref.json")
    capture = CollectedItem(
        item_id="capture-tpex-etf-pubmark",
        url=proof["url"],
        fetched_at="2026-12-02T12:00:00Z",
        published_at="2026-12-02T12:00:00Z",
        text="official empty capture",
        lang="zh-TW",
        hashed_author=None,
        raw_bytes=raw,
        raw_extension="json",
        extra_fields={
            "dataset": "tw_corporate_action_capture",
            "venue": "TPEx",
            "report": "etf_split",
            "trade_date": "2026-12-02",
            "exchange": "TPEx",
            "api_endpoint": proof["url"],
            "response_sha256": hashlib.sha256(raw).hexdigest(),
            "coverage_start": "2024-11-11",
            "coverage_end": "2026-12-02",
        },
    )
    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch, items=[capture])
    real_upsert = runtime.store.upsert_receipt
    failed: list[str] = []

    def fail_empty_mark_once(receipt):
        state = receipt.evidence_refs.get("corporate_action_index", {})
        if state.get("status") == "published" and not failed:
            failed.append(receipt.ingest_run_id)
            raise OSError("simulated empty capture publication mark failure")
        return real_upsert(receipt)

    monkeypatch.setattr(runtime.store, "upsert_receipt", fail_empty_mark_once)
    with pytest.raises(OSError, match="empty capture publication mark failure"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id="trace-empty-pubmark",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-empty-pubmark"),
        )
    run_id = failed[0]
    receipt = runtime.store.get_receipt(run_id)
    assert receipt is not None and receipt.status == "completed" and receipt.typed_failure is None
    assert receipt.evidence_refs["corporate_action_index"]["status"] == "pending"
    assert runtime.store.get_watermark(connector.connector_id) is not None
    assert read_corporate_actions(root, ["0050"], "2026-12-02", "2026-12-02")["actions"] == []

    monkeypatch.setattr(runtime.store, "upsert_receipt", real_upsert)
    restarted = create_runtime(data_dir=tmp_path / "data")
    restarted._register_or_validate_connector(connector)
    assert restarted.pipeline.corporate_action_recovery_error is None
    assert restarted.store.get_receipt(run_id).evidence_refs["corporate_action_index"]["status"] == "published"
    assert read_corporate_actions(root, ["0050"], "2026-12-02", "2026-12-02")["actions"] == []


@pytest.mark.parametrize("path_mode", ["age", "over_cap"])
@pytest.mark.parametrize("budget", ["bytes", "bundles"])
def test_b2_raw_cache_permission_failure_does_not_falsely_reclaim_or_delete_protected(
    tmp_path, monkeypatch, path_mode, budget
):
    from services.source_ingestion.connectors import collector_bundle as cb_mod

    adapter = cb_mod.CollectorBundleAdapter(
        connector_id=SOURCE,
        source_id=SOURCE,
        source_type="market",
        dataset="tw_corporate_action",
        attribution_required=True,
        raw_root=tmp_path,
    )
    base = tmp_path / "raw" / SOURCE / "tw_corporate_action"
    old = base / "date=2025-01-01" / "bundle-old"
    boundary = base / "date=2026-12-01" / "bundle-boundary"
    active = base / "date=2026-12-02" / "bundle-active"
    for folder in (old, boundary, active):
        folder.mkdir(parents=True)
        (folder / "raw.json").write_bytes(b"x" * 64)
    (boundary / "persisted_boundary.json").write_bytes(b"{}")

    if path_mode == "age":
        ancient = time.time() - 120 * 86400
        os.utime(old / "raw.json", (ancient, ancient))
        os.utime(old, (ancient, ancient))
        os.utime(boundary / "raw.json", (ancient, ancient))
        os.utime(boundary / "persisted_boundary.json", (ancient, ancient))
        os.utime(boundary, (ancient, ancient))
        monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_RETENTION_DAYS", 90)
    else:
        monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_RETENTION_DAYS", 0)

    protected_bytes = 64 + 66  # active (64) + boundary (64 + 2)
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BYTES", protected_bytes if budget == "bytes" else 4096)
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES", 2 if budget == "bundles" else 120)

    old.chmod(0o555)
    old.parent.chmod(0o555)
    try:
        with pytest.raises(cb_mod.SourceEvidenceError, match=r"cache cap exceeded: bytes=194/.*bundles=3/"):
            adapter._prune_corporate_action_raw_bundles({active.resolve()})
    finally:
        old.parent.chmod(0o755)
        old.chmod(0o755)

    assert (old / "raw.json").is_file()
    assert (boundary / "raw.json").is_file()
    assert (boundary / "persisted_boundary.json").is_file()
    assert (active / "raw.json").is_file()


@pytest.mark.parametrize("path_mode", ["age", "over_cap"])
def test_b2_raw_cache_partial_deletion_accounts_actual_retained_bytes_and_bundles(
    tmp_path, monkeypatch, path_mode
):
    from services.source_ingestion.connectors import collector_bundle as cb_mod

    adapter = cb_mod.CollectorBundleAdapter(
        connector_id=SOURCE,
        source_id=SOURCE,
        source_type="market",
        dataset="tw_corporate_action",
        attribution_required=True,
        raw_root=tmp_path,
    )
    base = tmp_path / "raw" / SOURCE / "tw_corporate_action"
    old = base / "date=2025-01-01" / "bundle-old"
    locked = old / "locked"
    mid = base / "date=2026-11-30" / "bundle-mid"
    boundary = base / "date=2026-12-01" / "bundle-boundary"
    active = base / "date=2026-12-02" / "bundle-active"
    locked.mkdir(parents=True)
    (old / "removable.json").write_bytes(b"r" * 40)
    (locked / "stuck.json").write_bytes(b"s" * 60)
    for folder in (mid, boundary, active):
        folder.mkdir(parents=True)
        (folder / "raw.json").write_bytes(b"x" * 64)
    (boundary / "persisted_boundary.json").write_bytes(b"{}")

    if path_mode == "age":
        ancient = time.time() - 120 * 86400
        for target in (old / "removable.json", locked / "stuck.json", locked, old):
            os.utime(target, (ancient, ancient))
        monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_RETENTION_DAYS", 90)
    else:
        monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_RETENTION_DAYS", 0)

    # Surviving old (60B) + boundary (66B) + active (64B) = 190B across 3 bundles.
    # Because old only partially deletes (40B removed, 60B and directory retained),
    # over-cap pruning must still delete mid (64B) to fit within 190B / 3 bundles.
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BYTES", 190)
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES", 3)
    locked.chmod(0o555)
    try:
        adapter._prune_corporate_action_raw_bundles({active.resolve()})
        assert not (old / "removable.json").exists()
        assert (locked / "stuck.json").is_file()
        assert not mid.exists()
        assert (boundary / "persisted_boundary.json").is_file()
        assert (active / "raw.json").is_file()

        # Tightening either byte cap (below 190B) or bundle cap (below 3) now fails closed.
        monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BYTES", 189)
        with pytest.raises(cb_mod.SourceEvidenceError, match=r"cache cap exceeded: bytes=190/189 bundles=3/3"):
            adapter._prune_corporate_action_raw_bundles({active.resolve()})

        monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BYTES", 4096)
        monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES", 2)
        with pytest.raises(cb_mod.SourceEvidenceError, match=r"cache cap exceeded: bytes=190/4096 bundles=3/2"):
            adapter._prune_corporate_action_raw_bundles({active.resolve()})
    finally:
        locked.chmod(0o755)

    assert (boundary / "raw.json").is_file()
    assert (active / "raw.json").is_file()


def test_b2_raw_cache_readonly_date_parent_retains_empty_bundle_slot_and_unreadable_fails_closed(
    tmp_path, monkeypatch
):
    from services.source_ingestion.connectors import collector_bundle as cb_mod

    adapter = cb_mod.CollectorBundleAdapter(
        connector_id=SOURCE,
        source_id=SOURCE,
        source_type="market",
        dataset="tw_corporate_action",
        attribution_required=True,
        raw_root=tmp_path,
    )
    base = tmp_path / "raw" / SOURCE / "tw_corporate_action"
    old = base / "date=2026-12-01" / "bundle-old"
    active = base / "date=2026-12-02" / "bundle-active"
    for folder in (old, active):
        folder.mkdir(parents=True)
        (folder / "raw.json").write_bytes(b"x" * 64)

    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_RETENTION_DAYS", 0)
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BYTES", 64)
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES", 1)

    # Writable bundle inside read-only date parent: raw.json is deleted (0B left),
    # but bundle-old dir itself cannot be unlinked so bundle count remains 2 > 1.
    old.parent.chmod(0o555)
    try:
        with pytest.raises(cb_mod.SourceEvidenceError, match=r"cache cap exceeded: bytes=64/64 bundles=2/1"):
            adapter._prune_corporate_action_raw_bundles({active.resolve()})
        assert not (old / "raw.json").exists()
        assert old.is_dir()
        assert (active / "raw.json").is_file()
    finally:
        old.parent.chmod(0o755)

    # Unreadable surviving bundle directory fails closed even under generous caps.
    blind = base / "date=2026-11-01" / "bundle-blind"
    blind.mkdir(parents=True)
    (blind / "raw.json").write_bytes(b"z" * 32)
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BYTES", 4096)
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES", 120)
    blind.chmod(0o000)
    blind.parent.chmod(0o555)
    try:
        with pytest.raises(cb_mod.SourceEvidenceError, match="unverifiable"):
            adapter._prune_corporate_action_raw_bundles({active.resolve()})
    finally:
        blind.parent.chmod(0o755)
        blind.chmod(0o755)


@pytest.mark.parametrize(
    ("unreadable_level", "mode"),
    [
        ("connector", 0o000),
        ("connector", 0o444),
        ("dataset", 0o000),
        ("dataset", 0o111),
        ("dataset", 0o444),
        ("date", 0o000),
        ("date", 0o111),
        ("date", 0o444),
    ],
)
def test_b2_raw_cache_unreadable_parent_fails_closed_preserving_protected_bundles(
    tmp_path, monkeypatch, unreadable_level, mode
):
    from services.source_ingestion.connectors import collector_bundle as cb_mod

    adapter = cb_mod.CollectorBundleAdapter(
        connector_id=SOURCE,
        source_id=SOURCE,
        source_type="market",
        dataset="tw_corporate_action",
        attribution_required=True,
        raw_root=tmp_path,
    )
    # Genuinely absent cache returns cleanly without error.
    adapter._prune_corporate_action_raw_bundles(set())

    base = tmp_path / "raw" / SOURCE / "tw_corporate_action"
    old = base / "date=2026-12-01" / "bundle-old"
    boundary = base / "date=2026-12-01-b" / "bundle-boundary"
    active = base / "date=2026-12-02" / "bundle-active"
    for folder in (old, boundary, active):
        folder.mkdir(parents=True)
        (folder / "raw.json").write_bytes(b"x" * 64)
    (boundary / "persisted_boundary.json").write_bytes(b"{}")

    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_RETENTION_DAYS", 0)
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BYTES", 64)
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES", 1)

    blocked = {
        "connector": base.parent,
        "dataset": base,
        "date": old.parent,
    }[unreadable_level]
    blocked.chmod(mode)
    try:
        with pytest.raises(cb_mod.SourceEvidenceError, match="unverifiable"):
            adapter._prune_corporate_action_raw_bundles({active})
        # Also fails closed under generous caps (never silently passes unverifiable cache).
        monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BYTES", 4096)
        monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES", 120)
        with pytest.raises(cb_mod.SourceEvidenceError, match="unverifiable"):
            adapter._prune_corporate_action_raw_bundles({active})
    finally:
        blocked.chmod(0o755)

    assert (old / "raw.json").is_file()
    assert (boundary / "persisted_boundary.json").is_file()
    assert (active / "raw.json").is_file()
    assert sum(p.stat().st_size for p in base.rglob("*") if p.is_file()) == 194


def test_b2_raw_cache_unreadable_only_date_and_final_recount_fail_closed(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import collector_bundle as cb_mod

    adapter = cb_mod.CollectorBundleAdapter(
        connector_id=SOURCE,
        source_id=SOURCE,
        source_type="market",
        dataset="tw_corporate_action",
        attribution_required=True,
        raw_root=tmp_path,
    )
    base = tmp_path / "raw" / SOURCE / "tw_corporate_action"
    base.mkdir(parents=True)
    # Genuinely empty readable cache returns cleanly.
    adapter._prune_corporate_action_raw_bundles(set())

    only_old = base / "date=2026-12-01" / "bundle-only"
    only_old.mkdir(parents=True)
    (only_old / "raw.json").write_bytes(b"x" * 64)
    # Initial empty scan with unreadable sole date=* dir fails closed.
    only_old.parent.chmod(0o000)
    try:
        with pytest.raises(cb_mod.SourceEvidenceError, match="unverifiable"):
            adapter._prune_corporate_action_raw_bundles(set())
    finally:
        only_old.parent.chmod(0o755)

    # Final recount also fails closed if a parent becomes unreadable after pruning.
    active = base / "date=2026-12-02" / "bundle-active"
    active.mkdir(parents=True)
    (active / "raw.json").write_bytes(b"y" * 64)
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_RETENTION_DAYS", 0)
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BYTES", 64)
    monkeypatch.setattr(cb_mod, "CORPORATE_ACTION_RAW_CACHE_MAX_BUNDLES", 1)

    real_remove = cb_mod.CollectorBundleAdapter._remove_corporate_action_raw_bundle

    def remove_then_lock_active_date(self, bundle_dir, prior_size):
        result = real_remove(self, bundle_dir, prior_size)
        active.parent.chmod(0o000)
        return result

    monkeypatch.setattr(cb_mod.CollectorBundleAdapter, "_remove_corporate_action_raw_bundle", remove_then_lock_active_date)
    try:
        with pytest.raises(cb_mod.SourceEvidenceError, match="unverifiable"):
            adapter._prune_corporate_action_raw_bundles({active.resolve()})
    finally:
        active.parent.chmod(0o755)
    assert not only_old.exists()
    assert (active / "raw.json").is_file()


@pytest.mark.parametrize("unreadable_level", ["dataset", "date"])
def test_b2_run_file_cleanup_unreadable_parent_fails_closed(tmp_path, monkeypatch, unreadable_level):
    from services.source_ingestion import market_data_storage as mds_mod

    writer = mds_mod.MarketDataStorageWriter(tmp_path)
    # Absent corporate-action run-file roots return cleanly.
    assert writer._cleanup_corporate_action_run_files(source=SOURCE, protected=set())["retained_files"] == 0

    norm_base = tmp_path / "normalized" / "tw_corporate_action"
    old_file = norm_base / "date=2026-12-01" / "run-old.jsonl"
    active_file = norm_base / "date=2026-12-02" / "run-active.jsonl"
    for path in (old_file, active_file):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 64)

    monkeypatch.setattr(mds_mod, "CORPORATE_ACTION_RUN_FILES_RETENTION_DAYS", 0)
    monkeypatch.setattr(mds_mod, "CORPORATE_ACTION_RUN_FILES_MAX_BYTES", 64)
    monkeypatch.setattr(mds_mod, "CORPORATE_ACTION_RUN_FILES_MAX_FILES", 1)

    blocked = old_file.parent if unreadable_level == "date" else norm_base
    blocked.chmod(0o000)
    try:
        with pytest.raises(ValueError, match="unverifiable"):
            writer._cleanup_corporate_action_run_files(source=SOURCE, protected={active_file})
    finally:
        blocked.chmod(0o755)
    assert old_file.is_file()
    assert active_file.is_file()


@pytest.mark.parametrize(
    ("failure_point", "sqlite_error_message"),
    [
        ("begin_immediate", "database is locked"),
        ("insert", "database or disk is full"),
        ("connect", "disk I/O error"),
    ],
)
def test_startup_recovery_sqlite_operational_error_leaves_pipeline_constructed_and_receipt_pending(
    tmp_path, monkeypatch, failure_point, sqlite_error_message
):
    from services.source_ingestion import corporate_action_reader as reader_mod
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch)
    real_upsert = runtime.store.upsert_receipt
    failed: list[str] = []

    # Simulate a committed run whose receipt remains pending after SQLite commit
    # (for example _mark_corporate_action_receipt_status failing on a full disk).
    def fail_publication_mark_once(receipt):
        state = receipt.evidence_refs.get("corporate_action_index", {})
        if state.get("status") == "published" and not failed:
            failed.append(receipt.ingest_run_id)
            raise OSError("simulated full-disk receipt status write failure")
        return real_upsert(receipt)

    monkeypatch.setattr(runtime.store, "upsert_receipt", fail_publication_mark_once)
    with pytest.raises(OSError, match="full-disk receipt status write failure"):
        runtime.pipeline.run_job(
            connector=connector,
            trace_id="trace-sqlite-recovery-setup",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-sqlite-recovery-setup"),
        )
    assert len(failed) == 1
    run_id = failed[0]
    pending_receipt = runtime.store.get_receipt(run_id)
    assert pending_receipt is not None and pending_receipt.status == "completed"
    assert pending_receipt.evidence_refs["corporate_action_index"]["status"] == "pending"

    monkeypatch.setattr(runtime.store, "upsert_receipt", real_upsert)

    # On restart, SQLite raises OperationalError on the corporate-action index during startup recovery:
    # IngestPipelineService construction must succeed, record corporate_action_recovery_error,
    # close the SQLite handle cleanly, and keep the receipt pending for a later retry.
    real_connect = reader_mod.sqlite3.connect
    actions_db = (root / "normalized/tw_corporate_action/actions.sqlite3").resolve()
    closed_handles: list[bool] = []

    class FailingSqliteConn:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            return self._inner.__exit__(exc_type, exc, tb)

        def execute(self, sql, *args, **kwargs):
            if failure_point == "begin_immediate" and sql.strip().upper() == "BEGIN IMMEDIATE":
                raise sqlite3.OperationalError(sqlite_error_message)
            if failure_point == "insert" and sql.strip().upper().startswith("SELECT COUNT(*) FROM REVISIONS"):
                raise sqlite3.OperationalError(sqlite_error_message)
            return self._inner.execute(sql, *args, **kwargs)

        def executescript(self, sql):
            return self._inner.executescript(sql)

        def close(self):
            closed_handles.append(True)
            return self._inner.close()

    def fail_corporate_action_sqlite_connect(database, *args, **kwargs):
        if Path(str(database)).resolve() == actions_db:
            if failure_point == "connect":
                raise sqlite3.OperationalError(sqlite_error_message)
            return FailingSqliteConn(real_connect(database, *args, **kwargs))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(reader_mod.sqlite3, "connect", fail_corporate_action_sqlite_connect)
    restarted = create_runtime(data_dir=tmp_path / "data")
    assert restarted.pipeline.corporate_action_recovery_error is not None
    assert "CorporateActionUnavailable" in restarted.pipeline.corporate_action_recovery_error
    assert sqlite_error_message in restarted.pipeline.corporate_action_recovery_error
    if failure_point != "connect":
        assert closed_handles == [True]
    still_pending = restarted.store.get_receipt(run_id)
    assert still_pending is not None and still_pending.status == "completed"
    assert still_pending.evidence_refs["corporate_action_index"]["status"] == "pending"

    # Once SQLite recovers, the next verified run (including no_new_data) idempotently finishes recovery.
    monkeypatch.setattr(reader_mod.sqlite3, "connect", real_connect)
    restarted._register_or_validate_connector(connector)
    next_run, _, _ = restarted.pipeline.run_job(
        connector=connector,
        trace_id="trace-sqlite-recovery-retry",
        trigger_type="scheduled",
        fetch_batch=restarted.pipeline.configured_fetch(connector.connector_id, trace_id="trace-sqlite-recovery-retry"),
    )
    assert next_run.run.status.value == "completed" and next_run.run.normalized_count == 0
    assert restarted.pipeline.corporate_action_recovery_error is None
    assert restarted.store.get_receipt(run_id).evidence_refs["corporate_action_index"]["status"] == "published"
    read = read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")
    assert {r["symbol"]: r["quantity_factor"] for r in read["actions"]} == {"0050": 4, "00631L": 22}
    with sqlite3.connect(root / "normalized/tw_corporate_action/actions.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 2


@pytest.mark.parametrize(
    ("exc_cls", "message"),
    [
        (sqlite3.OperationalError, "database is locked"),
        (sqlite3.OperationalError, "database or disk is full"),
        (sqlite3.OperationalError, "disk I/O error"),
        (sqlite3.DatabaseError, "database disk image is malformed"),
    ],
)
def test_persist_verified_actions_converts_sqlite_errors_with_cause(tmp_path, monkeypatch, exc_cls, message):
    from services.source_ingestion import corporate_action_reader as reader_mod

    root, result = write_and_pull(tmp_path, official_items(), seed_projection=False)
    rows = [r.metadata["normalized_row"] for r in result.records if r.metadata["dataset"] == "tw_corporate_action"]

    def fail_connect(*args, **kwargs):
        raise exc_cls(message)

    monkeypatch.setattr(reader_mod.sqlite3, "connect", fail_connect)
    with pytest.raises(CorporateActionUnavailable, match=message) as exc_info:
        persist_verified_actions(root, rows)
    assert isinstance(exc_info.value.__cause__, exc_cls)
    assert str(exc_info.value.__cause__) == message


def test_persist_verified_actions_converts_corrupt_db_and_max_page_count_refusal_atomically(tmp_path, monkeypatch):
    from services.source_ingestion import corporate_action_reader as reader_mod

    # 1. Corrupt SQLite file raises CorporateActionUnavailable from sqlite3.DatabaseError.
    corrupt_root, result = write_and_pull(tmp_path / "corrupt", official_items(), seed_projection=False)
    rows = [r.metadata["normalized_row"] for r in result.records if r.metadata["dataset"] == "tw_corporate_action"]
    db_path = corrupt_root / "normalized/tw_corporate_action/actions.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"not a valid sqlite database header" * 32)
    with pytest.raises(CorporateActionUnavailable) as exc_info:
        persist_verified_actions(corrupt_root, rows)
    assert isinstance(exc_info.value.__cause__, sqlite3.DatabaseError)

    # 2. Real SQLite max_page_count refusal converts OperationalError and rolls back atomically.
    cap_root, _ = write_and_pull(tmp_path / "cap", official_items(), seed_projection=True)
    before = read_corporate_actions(cap_root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")
    assert {r["symbol"]: r["reference_price"] for r in before["actions"]} == {"0050": 47.16, "00631L": 20.14}

    real_connect = reader_mod.sqlite3.connect

    class LowPageCapConn:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            return self._inner.__exit__(exc_type, exc, tb)

        def execute(self, sql, *args, **kwargs):
            if sql == "PRAGMA max_page_count=32768":
                page_count = self._inner.execute("PRAGMA page_count").fetchone()[0]
                return self._inner.execute(f"PRAGMA max_page_count={page_count}")
            return self._inner.execute(sql, *args, **kwargs)

        def executescript(self, sql):
            return self._inner.executescript(sql)

        def close(self):
            return self._inner.close()

    # Build a multi-row correction batch large enough to require allocating a new 4 KiB page.
    large_batch = []
    for idx in range(12):
        revised = copy.deepcopy(rows[0])
        revised.update(
            available_time=f"2026-12-03T12:{idx:02d}:00Z",
            reference_price=round(47.20 + idx * 0.01, 2),
            raw_note="x" * 1024,
        )
        large_batch.append(revised)

    monkeypatch.setattr(reader_mod.sqlite3, "connect", lambda *a, **kw: LowPageCapConn(real_connect(*a, **kw)))
    with pytest.raises(CorporateActionUnavailable, match="database or disk is full") as cap_exc:
        persist_verified_actions(cap_root, large_batch)
    assert isinstance(cap_exc.value.__cause__, sqlite3.OperationalError)

    # Restore normal connect and verify atomicity: zero partial rows committed and original data intact.
    monkeypatch.setattr(reader_mod.sqlite3, "connect", real_connect)
    after = read_corporate_actions(cap_root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")
    assert {r["symbol"]: r["reference_price"] for r in after["actions"]} == {"0050": 47.16, "00631L": 20.14}
    with sqlite3.connect(cap_root / "normalized/tw_corporate_action/actions.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 2


def test_publish_path_sqlite_operational_error_stays_fail_closed_and_atomic(tmp_path, monkeypatch):
    from services.source_ingestion import corporate_action_reader as reader_mod
    from services.source_ingestion.runtime import create_runtime

    runtime, connector, root, _ = setup_corporate_action_pipeline(tmp_path, monkeypatch)
    real_connect = reader_mod.sqlite3.connect
    actions_db = (root / "normalized/tw_corporate_action/actions.sqlite3").resolve()

    def fail_connect(database, *args, **kwargs):
        if Path(str(database)).resolve() == actions_db:
            raise sqlite3.OperationalError("database or disk is full")
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(reader_mod.sqlite3, "connect", fail_connect)
    with pytest.raises(CorporateActionUnavailable, match="database or disk is full") as exc_info:
        runtime.pipeline.run_job(
            connector=connector,
            trace_id="trace-publish-sqlite-full",
            trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-publish-sqlite-full"),
        )
    assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)

    failed_receipt = runtime.store.list_receipts(connector_id=SOURCE)[-1]
    assert failed_receipt.status == "failed"
    assert failed_receipt.typed_failure["stage"] == "corporate_action_index"
    wm = runtime.store.get_watermark(connector.connector_id)
    assert wm is None or wm.value is None
    with pytest.raises(CorporateActionUnavailable, match="not been ingested"):
        read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")

    monkeypatch.setattr(reader_mod.sqlite3, "connect", real_connect)
    retry_runtime = create_runtime(data_dir=tmp_path / "data")
    retry_runtime._register_or_validate_connector(connector)
    recovered, _, _ = retry_runtime.pipeline.run_job(
        connector=connector,
        trace_id="trace-publish-sqlite-retry",
        trigger_type="scheduled",
        fetch_batch=retry_runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-publish-sqlite-retry"),
    )
    assert recovered.run.status.value == "completed"
    assert retry_runtime.store.get_receipt(recovered.run.ingest_run_id).evidence_refs["corporate_action_index"]["status"] == "published"
    read = read_corporate_actions(root, ["0050.TWSE", "00631L"], "2025-06-11", "2026-03-31")
    assert {r["symbol"]: r["quantity_factor"] for r in read["actions"]} == {"0050": 4, "00631L": 22}
