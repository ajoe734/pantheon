"""MARKET-KEYED-FLOW-MARGIN-DAY-BUDGET-20261225: backfill of the flow and margin keyed partitions."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.backfill_keyed_aux_datasets import OFFICIAL_CHIP_DATASETS, backfill_store, main
from services.source_ingestion import daily_bars_store as dbs

FLOW, MARGIN = OFFICIAL_CHIP_DATASETS
DAYS = ("2026-12-21", "2026-12-22", "2026-12-23")


def _row(dataset: str, day: str, connector: str, symbol: int, value: int = 1, pad: str = "") -> dict:
    nrow = {"dataset": dataset, "date": day, "symbol": str(symbol), "market": "TW", "value": value, "pad": pad}
    return {"source_id": f"{connector}-{day}-{symbol}", "connector_id": connector, "dataset": dataset,
            "content_ref": "ref", "metadata": {"dataset": dataset, "normalized_row": nrow}}


def _run_file(root: Path, dataset: str, day: str, name: str, rows: list[dict]) -> None:
    path = root / "normalized" / dataset / f"date={day}" / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _seed(root: Path) -> None:
    for dataset in OFFICIAL_CHIP_DATASETS:
        for day in DAYS:
            _run_file(root, dataset, day, "run-1-tpex", [_row(dataset, day, "tpex", 5000 + i) for i in range(3)])
            _run_file(root, dataset, day, "run-2-twse", [_row(dataset, day, "twse", 1000 + i) for i in range(5)])
            _run_file(root, dataset, day, "run-3-twse", [_row(dataset, day, "twse", 1000, value=2)])


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _store(root: Path, dataset: str):
    return dbs.KeyedDatasetStore(root, dbs.KEYED_DATASETS[dataset])


def test_dry_run_counts_match_normalized_and_writes_nothing(tmp_path, capsys):
    _seed(tmp_path)
    before = _tree(tmp_path)
    assert main([str(tmp_path), "--datasets", *OFFICIAL_CHIP_DATASETS]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "dry_run" and _tree(tmp_path) == before
    assert not (tmp_path / "keyed").exists()
    for dataset in OFFICIAL_CHIP_DATASETS:
        result = report["datasets"][dataset]
        assert [d["date"] for d in result["dates"]] == ["2026-12-22", "2026-12-23"]
        for day in result["dates"]:
            assert day["rows_by_connector"] == {"tpex": 3, "twse": 5}
            assert day["normalized_rows"] == day["projected_rows"] == 8
            assert 0 < day["projected_bytes"] <= day["day_budget_bytes"] and not day["over_budget"]
        # the same key with two values is reported as a conflicting duplicate
        assert result["disagreement_dates"] == ["2026-12-22", "2026-12-23"]
        assert result["keyed_rows"] == 16


def test_apply_completes_a_partial_partition_and_publishes_the_projected_bytes(tmp_path):
    _seed(tmp_path)
    for dataset in OFFICIAL_CHIP_DATASETS:  # hosted shape: only the TPEx batch is stored
        _store(tmp_path, dataset).write_records([_row(dataset, "2026-12-22", "tpex", 5000 + i) for i in range(3)])
    dry = backfill_store(tmp_path, datasets=OFFICIAL_CHIP_DATASETS)
    applied = backfill_store(tmp_path, datasets=OFFICIAL_CHIP_DATASETS, apply=True)
    for dataset in OFFICIAL_CHIP_DATASETS:
        store = _store(tmp_path, dataset)
        assert store.partitions() == ["2026-12-22", "2026-12-23"]
        assert applied["datasets"][dataset]["verified_partitions"] == 2
        assert applied["datasets"][dataset]["verification_failures"] == []
        for day in dry["datasets"][dataset]["dates"]:
            manifest = store.read_manifest(day["date"])
            assert (manifest["row_count"], manifest["bytes"]) == (8, day["projected_bytes"])
    again = backfill_store(tmp_path, datasets=OFFICIAL_CHIP_DATASETS, apply=True)
    assert again["datasets"][FLOW]["partitions_written"] == 0
    assert again["datasets"][FLOW]["partitions_unchanged"] == 2


def test_a_refused_date_is_reported_and_the_later_date_is_still_applied(tmp_path, monkeypatch):
    pad = "".join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(100))
    _run_file(tmp_path, MARGIN, "2026-12-22", "big", [_row(MARGIN, "2026-12-22", "twse", 1000, pad=pad)])
    _run_file(tmp_path, MARGIN, "2026-12-23", "small", [_row(MARGIN, "2026-12-23", "twse", 1000)])
    monkeypatch.setitem(dbs.KEYED_DATASETS, MARGIN, replace(dbs.KEYED_DATASETS[MARGIN], day_budget_bytes=2_000))
    for apply in (False, True):
        result = backfill_store(tmp_path, datasets=(MARGIN,), apply=apply)["datasets"][MARGIN]
        (refused,) = result["over_budget_partitions"]
        assert refused["partition"] == "2026-12-22" and refused["bytes"] > refused["day_budget_bytes"] == 2_000
    assert _store(tmp_path, MARGIN).partitions() == ["2026-12-23"]
    assert main([str(tmp_path), "--datasets", MARGIN]) == 1


@pytest.mark.parametrize("since,dates", [(None, ["2026-12-22", "2026-12-23"]), ("2026-12-23", ["2026-12-23"])])
def test_since_bounds_the_dates(tmp_path, since, dates):
    _seed(tmp_path)
    report = backfill_store(tmp_path, datasets=(FLOW,), since=since)
    assert [d["date"] for d in report["datasets"][FLOW]["dates"]] == dates
