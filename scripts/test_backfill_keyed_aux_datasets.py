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


# -- stored-content check (--verify): what is stored against what the run files hold ------------

DAY = "2026-12-22"


def _rows(dataset: str) -> list[dict]:
    return [_row(dataset, DAY, "tpex", 5000 + i) for i in range(3)] + [_row(dataset, DAY, "twse", 1000 + i) for i in range(5)]


def _verify(root: Path, capsys, dataset: str = FLOW) -> tuple[int, dict]:
    before = _tree(root)
    code = main([str(root), "--datasets", dataset, "--verify"])
    assert _tree(root) == before
    return code, json.loads(capsys.readouterr().out)["datasets"][dataset]


@pytest.mark.parametrize("dataset", OFFICIAL_CHIP_DATASETS)
def test_verify_accepts_a_complete_day_and_keeps_extra_keys(tmp_path, capsys, dataset):
    _run_file(tmp_path, dataset, DAY, "run-1", _rows(dataset))
    _store(tmp_path, dataset).write_records([*_rows(dataset), _row(dataset, DAY, "twse", 9999)])
    code, result = _verify(tmp_path, capsys, dataset)
    check = result["dates"][0]["stored_check"]
    assert code == 0 and result["stored_complete"] and check["complete"] and check["reasons"] == []
    assert (check["expected_rows"], check["stored_rows"], check["extra_keys"]) == (8, 9, 1)
    assert check["by_connector"]["twse"] == {"expected": 5, "stored": 6, "missing": 0, "mismatched": 0, "extra": 1}
    assert [key[0] for key in check["sample_extra_keys"]] == ["9999"]


@pytest.mark.parametrize("dataset", OFFICIAL_CHIP_DATASETS)
@pytest.mark.parametrize("swap,missing,mismatched", [
    (_row("{}", DAY, "twse", 7777), 1, 0),  # same row count, one expected key absent
    (_row("{}", DAY, "twse", 1004, value=3), 0, 1),  # same keys, one stored value wrong
])
def test_verify_refuses_equal_counts_with_wrong_keys_or_content(tmp_path, capsys, dataset, swap, missing, mismatched):
    swap = json.loads(json.dumps(swap).replace("{}", dataset))
    _run_file(tmp_path, dataset, DAY, "run-1", _rows(dataset))
    _store(tmp_path, dataset).write_records([*_rows(dataset)[:-1], swap])
    code, result = _verify(tmp_path, capsys, dataset)
    check = result["dates"][0]["stored_check"]
    assert code == 1 and not result["stored_complete"] and not check["complete"]
    assert check["expected_rows"] == check["stored_rows"] == 8
    assert (check["missing_keys"], check["mismatched_keys"]) == (missing, mismatched)
    assert check["by_connector"]["twse"]["missing"] == missing
    assert check["by_connector"]["twse"]["mismatched"] == mismatched


def test_verify_partial_day_then_complete_after_apply(tmp_path, capsys):
    _seed(tmp_path)
    _store(tmp_path, FLOW).write_records(_rows(FLOW)[:3])
    code, result = _verify(tmp_path, capsys)
    first, second = (d["stored_check"] for d in result["dates"])
    assert code == 1 and first["reasons"] == ["missing_keys"] and second["reasons"] == ["no_keyed_partition", "missing_keys"]
    assert first["by_connector"]["tpex"] == {"expected": 3, "stored": 3, "missing": 0, "mismatched": 0, "extra": 0}
    assert first["by_connector"]["twse"] == {"expected": 5, "stored": 0, "missing": 5, "mismatched": 0, "extra": 0}
    assert first["conflicting_keys"] == 1
    assert main([str(tmp_path), "--datasets", FLOW, "--apply"]) == 0
    capsys.readouterr()
    code, result = _verify(tmp_path, capsys)
    assert code == 0 and result["stored_complete"]


@pytest.mark.parametrize("damage,reason", [
    ("part_missing", "stored_unreadable"),
    ("part_corrupt", "stored_unreadable"),
    ("manifest_invalid", "stored_unreadable"),
    ("manifest_digest", "manifest_mismatch"),
    ("old_key_version", "key_version_mismatch"),
    ("run_files_gone", "no_expected_rows"),
    ("run_files_empty", "no_expected_rows"),
    ("row_without_key", "rows_without_key"),
])
def test_verify_refuses_what_it_cannot_confirm(tmp_path, capsys, damage, reason):
    _run_file(tmp_path, FLOW, DAY, "run-1", _rows(FLOW))
    store = _store(tmp_path, FLOW)
    store.write_records(_rows(FLOW))
    manifest_path = tmp_path / "keyed" / FLOW / "_manifest" / f"date={DAY}.json"
    manifest = json.loads(manifest_path.read_text())
    part = store.base / manifest["files"][0]["path"]
    run_file = tmp_path / "normalized" / FLOW / f"date={DAY}" / "run-1.jsonl"
    if damage == "part_missing":
        part.unlink()
    elif damage == "part_corrupt":
        part.write_bytes(b"x" * part.stat().st_size)
    elif damage == "manifest_invalid":
        manifest_path.write_text("{")
    elif damage == "manifest_digest":
        manifest_path.write_text(json.dumps({**manifest, "content_digest": "0" * 64}))
    elif damage == "old_key_version":
        manifest.pop("key_version")
        manifest_path.write_text(json.dumps(manifest))
    elif damage == "run_files_gone":
        run_file.unlink()
    elif damage == "run_files_empty":
        run_file.write_text("")
    else:
        _run_file(tmp_path, FLOW, DAY, "run-2", [_row(FLOW, "bad date!", "twse", 1000)])  # no key: unusable date
    code, result = _verify(tmp_path, capsys)
    check = result["dates"][0]["stored_check"]
    assert code == 1 and not result["stored_complete"] and not check["complete"]
    assert any(item.startswith(reason) for item in check["reasons"]), check["reasons"]


def test_verify_without_any_date_is_not_complete(tmp_path, capsys):
    code, result = _verify(tmp_path, capsys)
    assert code == 1 and result["dates"] == [] and not result["stored_complete"]


@pytest.mark.parametrize("argv", [["--verify"], ["--datasets", FLOW, "--verify", "--apply"]])
def test_verify_is_read_only_and_for_flow_and_margin_only(tmp_path, argv):
    with pytest.raises(SystemExit) as refused:
        main([str(tmp_path), *argv])
    assert refused.value.code == 2 and _tree(tmp_path) == {}
