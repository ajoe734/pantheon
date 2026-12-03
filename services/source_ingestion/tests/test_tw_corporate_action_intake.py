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
