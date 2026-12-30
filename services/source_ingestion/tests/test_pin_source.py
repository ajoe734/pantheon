"""SOURCE-HOSTED-LISTING-STATE-AND-PIN-SOURCE-20261118: the read only pin source (acceptance 5 and 6)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.source_ingestion.connectors.base import IngestRun
from services.source_ingestion.pin_source import PIN_PATHS_ENV, PinSource, PinSourceUnavailable, main
from services.source_ingestion.scheduler import IngestReceipt, JsonlIngestScheduleStore

REPO = Path(__file__).resolve().parents[3]
RECORDED = REPO / "docs" / "deployment" / "evidence" / "S5-LOOPS-001" / "source-readbacks"
NOW = datetime.now(timezone.utc)


# ---- reproduce first: what recorded evidence really references --------------------------------------------


def test_recorded_paper_job_evidence_references_ingest_run_ids_and_trade_days():
    """S5-LOOPS-001 recorded readbacks (a paper job and its market snapshots): lineage.ingest_run_ids, the
    ingest_run_id of each source record and the snapshot point times are what the evidence references."""
    raw = {p.name: json.loads(p.read_text(encoding="utf-8")) for p in RECORDED.glob("*.json")}
    assert {"job-post.json", "snapshot-reload.json"} <= set(raw)
    pins = PinSource([RECORDED]).read()
    text = "\n".join(json.dumps(v) for v in raw.values())
    assert pins.files_read == len(raw)
    assert pins.run_ids >= {"ingest-65d1dd0d00d5", "ingest-3d71219942fd", "ingest-e276cb8baffe"}
    assert all(r in text for r in pins.run_ids)  # nothing invented
    # The recording names runs and storage refs but no trade date field: dates come from the run files below.
    assert pins.trade_dates == frozenset()


def test_dates_of_a_pinned_runs_files_are_pinned_dates(tmp_path):
    store = tmp_path / "market_data_store"
    for day, run in (("2026-09-04", "ingest-f8c3db055740"), ("2026-09-05", "ingest-other")):
        d = store / "normalized" / "tw_price_daily" / f"date={day}"
        d.mkdir(parents=True)
        (d / f"{run}.jsonl").write_text("{}")
    raw = store / "raw" / "src" / "tw_price_daily" / "date=2026-09-06"
    raw.mkdir(parents=True)
    (raw / "ingest-f8c3db055740.jsonl.gz").write_bytes(b"")
    pins = PinSource([RECORDED], run_files_root=store).read()
    assert "ingest-f8c3db055740" in pins.run_ids
    assert pins.trade_dates == {"2026-09-04", "2026-09-06"}  # not 09-05: that run is not pinned


def test_each_reference_field_is_read(tmp_path):
    (tmp_path / "gate_proof.json").write_text(json.dumps({"audit": {"ingest_run_id": "ingest-gate", "evidence_bundle_ref": "e"},
                                                         "storage": {"checksum": "c"}}))
    (tmp_path / "session.json").write_text(json.dumps({"lineage": {"ingest_run_ids": ["ingest-l1", "ingest-l2"]},
                                                      "points": [{"event_time": "2026-11-13T05:30:00Z"}]}))
    (tmp_path / "paper.jsonl").write_text("\n".join(json.dumps(x) for x in (
        {"metadata": {"ingest_run_id": "ingest-sig", "trade_date": "2026-11-12"}},
        {"provenance": {"source_ingest_run_id": "ingest-prov", "trade_dates": ["2026-11-10", "2026-11-11"]}})))
    pins = PinSource([tmp_path]).read()
    assert pins.run_ids == {"ingest-gate", "ingest-l1", "ingest-l2", "ingest-sig", "ingest-prov"}
    assert pins.trade_dates == {"2026-11-13", "2026-11-12", "2026-11-10", "2026-11-11"}


def test_it_is_read_only_and_adds_no_store(tmp_path):
    (tmp_path / "p.json").write_text(json.dumps({"ingest_run_id": "ingest-x"}))
    before = sorted((p.name, p.stat().st_mtime_ns) for p in tmp_path.rglob("*"))
    PinSource([tmp_path]).read()
    assert sorted((p.name, p.stat().st_mtime_ns) for p in tmp_path.rglob("*")) == before


# ---- fail closed ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("setup", ["not_configured", "missing", "bad_json", "too_big"])
def test_unresolvable_pins_raise_with_a_readable_reason(tmp_path, monkeypatch, setup):
    if setup == "not_configured":
        monkeypatch.delenv(PIN_PATHS_ENV, raising=False)
        source = PinSource.from_env()
        match = "pin_source_not_configured"
    elif setup == "missing":
        source, match = PinSource([tmp_path / "nowhere"]), "not found"
    elif setup == "bad_json":
        (tmp_path / "x.json").write_text("{oops")
        source, match = PinSource([tmp_path]), "not readable JSON"
    else:
        import services.source_ingestion.pin_source as ps

        monkeypatch.setattr(ps, "MAX_FILE_BYTES", 5)
        (tmp_path / "x.json").write_text(json.dumps({"ingest_run_id": "ingest-x"}))
        source, match = PinSource([tmp_path]), "over 5 bytes"
    with pytest.raises(PinSourceUnavailable, match=match):
        source.read()
    assert source.health()["resolved"] is False and match in source.health()["reason"]


def test_a_depth_limit_cannot_hide_pins(tmp_path, monkeypatch):
    monkeypatch.setattr("services.source_ingestion.pin_source.MAX_DEPTH", 2)
    path = tmp_path / "paper.json"
    path.write_text(json.dumps({"ledger": [{"ingest_run_id": "ingest-pinned"}]}))
    with pytest.raises(PinSourceUnavailable, match="exceeds depth"):
        PinSource([path]).run_ids()


def test_cli_writes_the_pinned_dates_for_the_cleanup_script(tmp_path, capsys):
    (tmp_path / "p.json").write_text(json.dumps({"ingest_run_id": "ingest-x", "trade_date": "2026-11-12"}))
    out = tmp_path / "dates.json"
    assert main(["--path", str(tmp_path / "p.json"), "--dates-out", str(out)]) == 0
    assert json.loads(out.read_text()) == ["2026-11-12"]  # the shape of cleanup_market_run_files --pinned-dates
    assert json.loads(capsys.readouterr().out)["pinned_run_ids"] == ["ingest-x"]
    assert main(["--path", str(tmp_path / "gone")]) == 2


# ---- receipt retention: the caller of pinned_run_ids -------------------------------------------------------------


def _ts(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row(record_type: str, record_id: str, payload: dict) -> bytes:
    return (json.dumps({"schema_version": "ingest_schedule_store.v1", "record_type": record_type,
                        "record_id": record_id, "payload": payload}, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _journal(path: Path) -> None:
    """Two receipts past retention (60 days) of different connectors, each followed by a newer run so that
    neither is the newest run of its connector; one newer receipt."""
    with path.open("wb") as handle:
        for run_id, connector, age in (("ingest-pinned", "a", 60), ("ingest-unpinned", "b", 60),
                                       ("ingest-newer-a", "a", 1), ("ingest-newer-b", "b", 1)):
            receipt = IngestReceipt(
                ingest_run_id=run_id, connector_id=connector, status="completed", trigger_type="scheduled", trace_id="t",
                started_at=_ts(age), finished_at=_ts(age), raw_count=3, normalized_count=3, rejected_count=0,
                watermark="w", source_timestamp=_ts(age), source_timestamp_status="valid", created_at=_ts(age))
            run = IngestRun(ingest_run_id=run_id, connector_id=connector, source_type="market", trigger_type="scheduled",
                            trace_id="t", started_at=_ts(age), raw_count=3, normalized_count=3, status="completed")
            handle.write(_row("ingest_run", run_id, run.to_dict()))
            handle.write(_row("ingest_receipt", run_id, receipt.to_dict()))


def test_a_receipt_past_retention_that_a_pin_references_is_kept_and_one_without_a_pin_is_dropped(tmp_path):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "gate_proof.json").write_text(json.dumps({"audit": {"ingest_run_id": "ingest-pinned"}}))
    path = tmp_path / "j.jsonl"
    _journal(path)
    store = JsonlIngestScheduleStore(path, retention_days=30, pinned_run_ids=PinSource([evidence]).run_ids)
    assert "ingest-pinned" in store._receipts  # referenced by a proof: kept
    assert "ingest-unpinned" not in store._receipts  # no pin: dropped
    assert {"ingest-newer-a", "ingest-newer-b"} <= set(store._receipts)
    assert store.journal_stats()["receipt_pin_source"] == {"resolved": True, "pinned_run_id_count": 1}


def test_when_the_pins_cannot_be_resolved_retention_drops_nothing_and_health_says_why(tmp_path):
    path = tmp_path / "j.jsonl"
    _journal(path)
    store = JsonlIngestScheduleStore(path, retention_days=30, pinned_run_ids=PinSource([tmp_path / "evidence-not-mounted"]).run_ids)
    assert {"ingest-pinned", "ingest-unpinned", "ingest-newer-a", "ingest-newer-b"} <= set(store._receipts)
    pin = store.journal_stats()["receipt_pin_source"]
    assert pin["resolved"] is False and pin["retention_dropped_nothing"] is True
    assert "pin evidence path not found" in pin["reason"]
    # the same journal with resolvable evidence drops the unpinned receipt: the difference is the pin source
    (tmp_path / "evidence").mkdir()
    again = JsonlIngestScheduleStore(path, retention_days=30, pinned_run_ids=PinSource([tmp_path / "evidence"]).run_ids)
    assert "ingest-unpinned" not in again._receipts and "ingest-pinned" not in again._receipts


def test_runtime_wires_the_pin_source_and_reports_an_unset_path(tmp_path, monkeypatch):
    from services.source_ingestion.runtime import SourceIngestionRuntime

    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path))
    monkeypatch.delenv(PIN_PATHS_ENV, raising=False)
    _journal(SourceIngestionRuntime().SCHEDULE_STORE_PATH)  # a journal with receipts past retention
    runtime = SourceIngestionRuntime()
    assert runtime.store._pinned_run_ids == runtime.pin_source.run_ids
    assert {"ingest-pinned", "ingest-unpinned"} <= set(runtime.store._receipts)  # unset: nothing is dropped
    pin = runtime._source_runtime_metrics()["ingest_schedule_journal"]["receipt_pin_source"]
    assert pin["resolved"] is False and "pin_source_not_configured" in pin["reason"]


# ---- governed dataset ids (SOURCE-RETENTION-PINS-WIRED-20261224) ---------------------------------------------

GMD = "gmd-2026-12-16-2bf5c0d835c4f9357e61e4479a5c232ecef98797"  # recorded hosted id shape


def _stored_days(root: Path, days) -> Path:
    manifests = root / "daily_bars" / "_manifest"
    manifests.mkdir(parents=True, exist_ok=True)
    for day in days:
        (manifests / f"date={day}.json").write_text("{}")
    return root


def _gate_receipt(tmp_path: Path, ref: str) -> Path:
    path = tmp_path / "backtest_runs.json"
    path.write_text(json.dumps({"bt-1": {"dataset_id": ref.removeprefix("daily_bars:"), "source_dataset_refs": [ref]}}))
    return path


def test_a_governed_dataset_reference_pins_the_stored_days_up_to_its_end_day(tmp_path):
    store = _stored_days(tmp_path / "store", ("2026-12-15", "2026-12-16", "2026-12-17"))
    pins = PinSource([_gate_receipt(tmp_path, f"daily_bars:{GMD}")], run_files_root=store).read()
    assert pins.dataset_ids == {GMD}
    assert pins.trade_dates == {"2026-12-15", "2026-12-16"}  # not 12-17: after the dataset's end day


def test_the_pinned_window_is_the_governed_market_window(tmp_path):
    from services.research.governed_market_dataset import MarketPolicy, settled_market_policy
    from services.source_ingestion.pin_source import GOVERNED_WINDOW_DAYS

    assert GOVERNED_WINDOW_DAYS == MarketPolicy().window_days == settled_market_policy().window_days
    start = datetime(2022, 1, 1)
    days = [(start + timedelta(days=i)).date().isoformat() for i in range(GOVERNED_WINDOW_DAYS + 5)]
    ref = f"gmd-{days[-1]}-{'a' * 40}"
    pins = PinSource([_gate_receipt(tmp_path, ref)], run_files_root=_stored_days(tmp_path / "s", days)).read()
    assert pins.trade_dates == set(days[5:])


@pytest.mark.parametrize("ref", [f"daily_bars:{GMD}", "daily_bars:gmd-2026-12-16-short", "daily_bars:latest",
                                 "gmd-not-an-id", "governed-market:us-daily"])
def test_an_unresolved_daily_bars_reference_refuses(tmp_path, ref):
    store = _stored_days(tmp_path / "store", ("2026-12-15",))  # the end day of GMD is not stored
    source = PinSource([_gate_receipt(tmp_path, ref)], run_files_root=store)
    with pytest.raises(PinSourceUnavailable, match="unresolved dataset reference"):
        source.read()
    with pytest.raises(PinSourceUnavailable, match="unresolved dataset reference"):
        source.run_ids()
    assert source.health()["resolved"] is False


def test_receipt_retention_requires_the_governed_end_day_even_for_run_ids_only(tmp_path):
    gate = _gate_receipt(tmp_path, GMD)
    paper = tmp_path / "paper.json"
    paper.write_text(json.dumps({"ingest_run_id": "ingest-pinned"}))
    root = _stored_days(tmp_path / "market", ["2026-12-15"])
    source = PinSource([paper, gate], run_files_root=root)
    path = tmp_path / "journal.jsonl"
    _journal(path)
    before = path.read_bytes()
    store = JsonlIngestScheduleStore(path, retention_days=30, pinned_run_ids=source.run_ids)
    assert store.journal_stats()["receipt_pin_source"]["retention_dropped_nothing"] is True
    assert path.read_bytes() == before
    _stored_days(root, ["2026-12-16"])
    assert source.run_ids() == {"ingest-pinned"}
    store = JsonlIngestScheduleStore(path, retention_days=30, pinned_run_ids=source.run_ids)
    assert set(store._receipts) == {"ingest-pinned", "ingest-newer-a", "ingest-newer-b"}


def test_dated_daily_bars_references_of_member_books_pin_their_day(tmp_path):
    refs = ["daily_bars:2026-12-09:tw-official:q:TWSE:2330:h",  # governed_official_open_source
            "daily_bars:2026-11-18:collector:collector-tw-twse-price-history:twse-price-history-2026-11-18-0050:deadbeef1234",
            "daily_bars://2330.TWSE/2026-11-19"]
    (tmp_path / "book.json").write_text(json.dumps({"rows": [{"source_ref": r} for r in refs]}))
    assert PinSource([tmp_path]).read().trade_dates == {"2026-12-09", "2026-11-18", "2026-11-19"}


def test_a_governed_reference_without_a_store_refuses_and_a_logical_id_pins_nothing(tmp_path):
    with pytest.raises(PinSourceUnavailable, match="no market data store root"):
        PinSource([_gate_receipt(tmp_path, GMD)]).read()
    with pytest.raises(PinSourceUnavailable, match="no market data store root"):
        PinSource([_gate_receipt(tmp_path, GMD)]).run_ids()
    assert PinSource([_gate_receipt(tmp_path, "governed-market:tw-daily")]).read().trade_dates == frozenset()


def test_paper_ledger_and_member_book_sessions_are_pinned_as_taipei_days(tmp_path):
    (tmp_path / "paper-account-a.json").write_text(json.dumps({
        "schema_version": "paper_performance_ledger.v1", "turnover_by_session": {"2026-12-01": 1.0},
        "last_futures_mark_session_date": "2026-12-02",
        "performance_window": {"values": [{"as_of": "2026-12-03T05:30:00Z", "portfolio_value": 1.0}]}}))
    (tmp_path / "book.json").write_text(json.dumps({"schema_version": "member_virtual_books.v1", "books": {
        "k": {"observations": [{"event_time": "2026-12-03T20:00:00Z", "price": 1.0}]}}}))
    assert PinSource([tmp_path]).read().trade_dates == {"2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"}


def test_patterns_and_exclusions_leave_out_lock_files_and_the_lifecycle_outbox(tmp_path):
    for name in ("rb-a-0123456789ab.json", "rb-a-0123456789ab.json.lifecycle-outbox.json",
                 "rb-a-0123456789ab.json.lifecycle-outbox.json.member-books.json", "other.json"):
        (tmp_path / name).write_text(json.dumps({"ingest_run_id": name}))
    (tmp_path / "rb-a-0123456789ab.json.lock").write_text("not json")
    pins = PinSource([f"{tmp_path}/rb-*.json", f"{tmp_path}/*.member-books.json", "!*.lifecycle-outbox.json"]).read()
    assert pins.run_ids == {"rb-a-0123456789ab.json", "rb-a-0123456789ab.json.lifecycle-outbox.json.member-books.json"}
    assert PinSource([f"{tmp_path}/paper-account-*.json"]).read().files_read == 0  # no account yet
    with pytest.raises(PinSourceUnavailable, match="not found"):
        PinSource([f"{tmp_path}/member-books/*.json"]).read()


@pytest.mark.parametrize("replacements", [1, 99])
def test_a_file_replaced_during_the_scan_is_rescanned_or_refused(tmp_path, monkeypatch, replacements):
    import services.source_ingestion.pin_source as ps

    path = tmp_path / "paper-account-a.json"
    path.write_text(json.dumps({"ingest_run_id": "ingest-old"}))
    real_fstat, done = ps.os.fstat, []

    def fstat_then_replace(fd):
        st = real_fstat(fd)
        if len(done) < replacements:
            done.append(1)
            tmp = tmp_path / "next.tmp"
            tmp.write_text(json.dumps({"ingest_run_id": f"ingest-new-{len(done)}"}))
            tmp.replace(path)  # the atomic rewrite every paper writer uses
        return st

    monkeypatch.setattr(ps.os, "fstat", fstat_then_replace)
    if replacements == 1:
        assert PinSource([path]).read().run_ids == {"ingest-new-1"}  # never the replaced content
    else:
        with pytest.raises(PinSourceUnavailable, match="changed while it was read"):
            PinSource([path]).read()
