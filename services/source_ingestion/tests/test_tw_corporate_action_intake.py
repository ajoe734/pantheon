"""Verified bundles -> existing normalized writer + indexed official event reader."""
import copy
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.source_ingestion.connector_definitions import get_connector_definition
from services.source_ingestion.connectors.collector_bundle import CollectorBundleAdapter, LocalDirectoryBundleTransport, deferred_collector_acknowledgement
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
