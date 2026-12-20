"""Portable store identity, legacy admission and read-only inventory."""
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys

import pytest

from scripts.probe_research_store_content_digests import probe
from services.execution.lean_runtime.instrument_candidates import _store_version
from services.research.governed_market_dataset import MarketPolicy, _snapshot_id, _window_manifests
from services.source_ingestion import daily_bars_store as bars, runtime
from services.source_ingestion.daily_bars_completion import partition_files
from services.source_ingestion.daily_bars_reader import DailyBarsReader
from services.source_ingestion.market_data_storage import latest_stored_industry_codes
from services.source_ingestion.requirement_state import LatestMarketSnapshotStore
from services.source_ingestion.snapshot_universe import SnapshotUniverse
from services.source_ingestion.survivorship_attestation import attest_daily_bars_window
from services.source_ingestion.tests.test_snapshot_universe import TARGET, _record
from services.source_ingestion.tests.test_survivorship_attestation import _build_dual_run_files_and_keyed_store


def _identity(root, days, work):
    policy = MarketPolicy()
    _, digests = _window_manifests(DailyBarsReader(root), None, policy)
    daily = bars.DailyBarsStore(root)
    bindings = []
    for day in days:
        manifest = daily.read_manifest(day)
        ev = bars.valid_day_survivorship_evidence(manifest, lineage_path=root / "lineage" / f"date={day}.json")
        bindings.append(ev["binding_digest"])
        for entry in manifest["files"]:
            assert entry["sha256"] == hashlib.sha256((daily.bars_dir / entry["path"]).read_bytes()).hexdigest()
    for path in sorted(root.glob("keyed/*/_manifest/date=*.json")):
        manifest = json.loads(path.read_bytes())
        summary = bars.valid_keyed_survivorship_summary(manifest, base_dir=path.parent.parent)
        bindings.append(summary["binding_digest"])
    result = attest_daily_bars_window(root, days)
    assert result["evidence_digest"] and result["includes_delisted"]
    authority = root / "instrument_authority_summary.json"
    runtime.register_instrument_authority_summary(root, authority)
    try:
        assert runtime._single_root_instrument_authority(root, from_bars=False) == {"3008": (TARGET,)}
        keys = json.loads(authority.read_bytes())["dates"]
        assert keys
    finally:
        runtime.register_instrument_authority_summary(root, None)
    universe = SnapshotUniverse(LatestMarketSnapshotStore(work / f"{root.name}.jsonl"),
                                storage_root=root, state_path=work / f"{root.name}.state",
                                connector_market=lambda _: "TW")
    observed = universe.seed(TARGET).observed_at
    assert observed == f"{days[0]}T09:00:00Z"
    return (bindings, result["evidence_digest"], _snapshot_id(digests, policy), keys,
            _store_version(daily.manifest_dir), observed)


def test_touch_copy_keeps_identity_and_uses_summaries(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    root, days = _build_dual_run_files_and_keyed_store(tmp_path / "original")
    day = days[0]
    manifest = root / "daily_bars" / "_manifest" / f"date={day}.json"
    doc = json.loads(manifest.read_bytes())
    doc.pop("lineage_captures")
    manifest.write_text(json.dumps(doc))
    assert bars.DailyBarsStore(root).summarize_day_survivorship(day)["written"]
    for parent in ("raw/source", "normalized"):
        path = root / parent / "tw_price_daily" / f"date={day}" / "ingest-1.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = _record(TARGET, day, 1, provisional=False).to_dict()
        row["metadata"]["symbol_canonical"] = TARGET
        path.write_text(json.dumps(row) + "\n")
    before = _identity(root, days, tmp_path)
    copy = shutil.copytree(root, tmp_path / "copy")
    for i, path in enumerate(sorted(copy.rglob("*"))):
        if path.is_file():
            path.touch()
        os.utime(path, (1000000000 + i, 1000000000 + i))

    def unexpected(*args, **kwargs):
        pytest.fail("copied store should reuse summaries and recorded part hashes")

    original_hash = bars.file_sha256

    def check_hash(path):
        if path.suffix in (".gz", ".parquet"):
            unexpected()
        return original_hash(path)

    monkeypatch.setattr(bars, "file_sha256", check_hash)
    monkeypatch.setattr(bars.KeyedDatasetStore, "_read_partition", unexpected)
    monkeypatch.setattr(runtime, "_scan_run_file_symbols_checked", unexpected)
    assert _identity(copy, days, tmp_path) == before
    assert probe(copy)["valid_content"] > 0
    path = next(copy.glob("keyed/*/_manifest/date=*.json"))
    manifest = json.loads(path.read_bytes())
    part = path.parent.parent / manifest["files"][0]["path"]
    part.write_bytes(part.read_bytes() + b"x")
    assert bars.valid_keyed_survivorship_summary(manifest, base_dir=path.parent.parent) is None
    assert probe(copy)["invalid_reasons"] == {"part_missing_or_size_changed": 1}


def _v1_store(root):
    dataset = "tw_trading_holidays"
    day = "2026-10-13"
    store = bars.KeyedDatasetStore(root, bars.KEYED_DATASETS[dataset])
    row = {"dataset": dataset, "venue": "TWSE", "date": day, "trade_date": day, "holiday_name": "test",
           "closed": True, "api_endpoint": "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?x"}
    record = {"source_id": "h", "connector_id": "c", "dataset": dataset, "metadata": {"normalized_row": row}}
    store.write_records([record])
    doc = store.read_manifest(day)
    entry, = doc["files"]
    entry.pop("sha256")
    part = store.base / entry["path"]
    st = part.stat()
    payload = {k: doc[k] for k in ("dataset", "partition", "key_fields", "row_count", "bytes", "files", "content_digest")}
    payload["file_signatures"] = [[entry["path"], st.st_size, st.st_mtime_ns, st.st_ctime_ns]]
    doc["survivorship_summary"].update(schema_version="keyed_survivorship_summary.v1", binding_digest=bars._sha(payload))
    store._write_manifest_atomic(day, doc)
    return store, doc, part, record


@pytest.mark.parametrize("rebuild", [True, False])
def test_legacy_validated_then_upgraded(tmp_path, rebuild, monkeypatch):
    store, doc, part, record = _v1_store(tmp_path)
    day = doc["partition"]
    assert probe(tmp_path)["valid_old"] == 1
    before = attest_daily_bars_window(tmp_path, [day])
    assert before["evidence_digest"] and store.read_manifest(day) == doc
    if rebuild:
        store.write_records([record])
    else:
        monkeypatch.setattr(bars.KeyedDatasetStore, "_read_partition", lambda *_: pytest.fail("decoded v1 rows"))
        assert bars.valid_keyed_survivorship_summary(doc, base_dir=store.base)["closed_days"]
    assert probe(tmp_path)["valid_content"] == 1
    assert store.read_manifest(day)["files"][0]["sha256"] == hashlib.sha256(part.read_bytes()).hexdigest()
    assert attest_daily_bars_window(tmp_path, [day]) == before


def test_changed_legacy_refused_and_probe_read_only(tmp_path):
    store, doc, part, _ = _v1_store(tmp_path)
    command = [sys.executable, "scripts/probe_research_store_content_digests.py", str(tmp_path)]
    assert json.loads(subprocess.check_output(command, timeout=20))["valid_old"] == 1
    part.write_bytes(b"x" * part.stat().st_size)
    assert bars.valid_keyed_survivorship_summary(doc, base_dir=store.base) is None
    result = subprocess.run(command, capture_output=True, timeout=20)
    assert result.returncode == 1
    assert json.loads(result.stdout)["invalid_reasons"] == {"legacy_binding_mismatch_possible_file_times": 1}
    assert store.read_manifest(doc["partition"]) == doc


def test_record_order_and_industry_version_ignore_file_times(tmp_path):
    base = tmp_path / "normalized/tw_industry_classification"
    directory = base / "date=2026-10-01"
    directory.mkdir(parents=True)
    for name, hour, code in [("run-a", 9, "24"), ("run-z", 7, "22")]:
        row = {"observed_at": f"2026-10-01T0{hour}:00:00Z", "symbol": "2330", "venue": "TWSE",
               "industry_code_raw": code}
        (directory / f"{name}.jsonl").write_text(json.dumps({"metadata": row}))
    version = _store_version(base, "date=*/*.jsonl")
    path = directory / "run-z.jsonl"
    os.utime(path, (1, 1))
    assert [p.stem for p in partition_files(directory)] == ["run-a", "run-z"]
    path.touch()
    assert latest_stored_industry_codes(tmp_path, "TWSE") == {"2330": "24"}
    assert _store_version(base, "date=*/*.jsonl") == version
    path.write_text(path.read_text().replace('"22"', '"23"'))
    assert _store_version(base, "date=*/*.jsonl") != version


def test_authority_hashes_compressed_bytes_during_scan(tmp_path):
    path = tmp_path / "run.jsonl.gz"
    payload = gzip.compress(b'{"metadata":{"symbol_canonical":"2330.TWSE"}}\n', mtime=0)
    path.write_bytes(payload)
    pairs, digest = runtime._scan_run_file_symbols_checked(path)
    assert pairs == (("2330", "2330.TWSE"),)
    assert digest == hashlib.sha256(payload).hexdigest()
