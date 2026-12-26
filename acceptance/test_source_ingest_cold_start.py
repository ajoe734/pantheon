"""Counterexamples for acceptance/source_ingest_cold_start.py. Synthetic data only: no hosted claim."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from acceptance import source_ingest_cold_start as judge

REPO = Path(__file__).resolve().parents[1]
IMAGE, OLD_IMAGE, SHA = "sha256:new", "sha256:old", "f" * 40
EPOCH = 1_800_000_000.0


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "123Z")  # docker nanoseconds


def _lines(*, app_s=40.0, rss=3000.0, hashed=0, files_read=0, summary="loaded") -> list[dict]:
    """One boot in the shape StartupClock writes."""
    def stage(name, elapsed, **facts):
        before = {} if name == "module_import" else {"rss_before_mb": 75.0}
        return {"event": judge.STAGE_EVENT, "stage": name, "elapsed_s": elapsed, "rss_mb": 500.0, **before, **facts}

    stages = [
        stage("module_import", 2.0),
        stage("schedule_store", 10.0, bytes=1000, runs=3, receipts=3),
        stage("warm_latest_record", 5.0, connectors=2, source_records_scanned=9),
        stage("warm_instrument_authority", 3.0, tickers=4, date_dirs=2, summary_hit_dates=2, files_read=files_read,
              bytes_read=0, hashed_files=1 if hashed else 0, hashed_bytes=hashed, summary=summary),
        stage("warm_controller_readback", 9.0),
    ]
    stages[2]["rss_mb"] = rss
    return stages + [
        {"event": judge.TOTAL_EVENT, "scope": "runtime", "total_s": app_s - 2.5, "process_age_s": app_s + 0.4,
         "rss_mb": 900.0, "stages_s": {s["stage"]: s["elapsed_s"] for s in stages[1:]}},
        {"event": judge.TOTAL_EVENT, "scope": "app_ready", "total_s": app_s, "process_age_s": app_s + 0.5,
         "rss_mb": 900.0, "stages_s": {"module_import": 2.0}},
    ]


def _write(root: Path, name: str, lines, *, started=EPOCH, image=IMAGE, revision=SHA, container="c1",
           logged_offset=0.0) -> None:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "identity.json").write_text(json.dumps(
        {"container_id": container, "started_at": _iso(started), "image_id": image, "revision": revision}))
    text = []
    for line in lines:
        at = started + line.get("process_age_s", 0.5) + logged_offset
        text.append(line if isinstance(line, str) else f"{_iso(at)} {json.dumps(line, sort_keys=True)}")
    (directory / "startup.log").write_text("\n".join(text) + "\n")


def _two(tmp_path, first=None, second=None, **second_kwargs) -> dict:
    _write(tmp_path, "a", _lines() if first is None else first)
    _write(tmp_path, "b", _lines() if second is None else second, **{"started": EPOCH + 3600, **second_kwargs})
    return judge.evaluate(tmp_path, image_id=IMAGE, revision=SHA)


def test_two_complete_starts_pass_and_report_each_stage_cost(tmp_path):
    report = _two(tmp_path, first=_lines(hashed=4096))  # the first start may hash once (summary upgrade)
    assert (report["status"], report["exit_code"], report["reasons"]) == ("passed", 0, [])
    assert set(report["checks"].values()) == {"passed"}
    assert report["denominator"] == {"starts_given": 2, "starts_judged": 2, "starts_required": 2,
                                     "judged_without_problems": 2}
    first, second = report["starts"]
    assert (first["summary"]["hashed_bytes"], second["summary"]["hashed_bytes"]) == (4096, 0)
    assert first["summary"]["full_hit"] is True
    assert first["stages"]["schedule_store"]["receipts"] == 3
    assert first["stages"]["warm_latest_record"]["source_records_scanned"] == 9
    assert set(first["totals"]) == {"runtime", "app_ready"} and first["max_rss_mb"] == 3000.0


def test_runtime_and_app_ready_of_one_start_are_not_two_starts(tmp_path):
    lines = _lines()
    assert sum(line["event"] == judge.TOTAL_EVENT for line in lines) == 2  # counting total lines would say two
    _write(tmp_path, "a", lines)
    report = judge.evaluate(tmp_path, image_id=IMAGE)
    assert report["status"] == "unproven" and report["denominator"]["starts_judged"] == 1
    assert "fewer_than_two_distinct_starts" in report["reasons"]


def test_the_same_start_copied_twice_is_not_two_starts(tmp_path):
    report = _two(tmp_path, started=EPOCH)
    assert report["status"] == "unproven"
    assert {"same_start_given_twice", "fewer_than_two_distinct_starts"} <= set(report["reasons"])


def test_an_older_log_under_a_new_identity_is_rejected(tmp_path):
    report = _two(tmp_path, logged_offset=-3600.0)
    assert report["status"] == "unproven" and "b:log_is_from_another_start" in report["reasons"]


def _drop(name):
    return lambda lines: [x for x in lines if x.get("stage", x.get("scope")) != name]


def _edit(name, field, value):
    def change(lines):
        next(x for x in lines if x.get("stage", x.get("scope")) == name)[field] = value
        return lines
    return change


def _extra_stage(**values):
    """A stage outside the required five, as the runtime writes several."""
    def change(lines):
        line = {"event": judge.STAGE_EVENT, "stage": "evidence_repository", "elapsed_s": 1.0, "rss_mb": 500.0,
                "rss_before_mb": 75.0, **values}
        lines[-2]["stages_s"][str(line["stage"])] = line["elapsed_s"]
        return lines[:1] + [line] + lines[1:]
    return change


@pytest.mark.parametrize("change,reason", [
    (_drop("app_ready"), "missing_total:app_ready"),
    (_drop("runtime"), "missing_total:runtime"),
    (lambda lines: lines[-2:-1], "missing_total:app_ready"),  # only the runtime total
    (lambda lines: lines[-1:], "missing_stage:schedule_store"),
    (_drop("module_import"), "missing_stage:module_import"),
    (_drop("schedule_store"), "missing_stage:schedule_store"),
    (_drop("warm_latest_record"), "missing_stage:warm_latest_record"),
    (_drop("warm_instrument_authority"), "missing_stage:warm_instrument_authority"),
    (_drop("warm_controller_readback"), "missing_stage:warm_controller_readback"),
    (lambda lines: lines + lines, "more_than_one_boot_in_log"),
    (lambda lines: [x for pair in zip(lines, _lines()) for x in pair], "more_than_one_boot_in_log"),
    (lambda lines: lines + lines[1:2], "repeated_stage:schedule_store"),
    (lambda lines: lines + lines[-1:], "repeated_total:app_ready"),
    (lambda lines: lines[:1] + lines[-2:] + lines[1:-2], "lines_out_of_order"),
    (lambda lines: [*lines, '{"event": "source_ingest_startup_st'], "malformed_startup_line"),
    (lambda lines: [], "missing_total:app_ready"),
    (_edit("schedule_store", "elapsed_s", 11.0), "total_does_not_match_stages:runtime"),
    (_edit("app_ready", "total_s", float("nan")), "invalid_or_missing:app_ready.total_s"),
    (_edit("app_ready", "total_s", -1), "invalid_or_missing:app_ready.total_s"),
    (_edit("app_ready", "total_s", "40"), "invalid_or_missing:app_ready.total_s"),
    (_edit("app_ready", "total_s", 1.0), "app_ready_shorter_than_runtime"),
    (_edit("app_ready", "process_age_s", None), "log_not_bound_to_start"),
    (_edit("warm_latest_record", "rss_mb", None), "invalid_or_missing:warm_latest_record.rss_mb"),
    (_edit("warm_latest_record", "source_records_scanned", None),
     "invalid_or_missing:warm_latest_record.source_records_scanned"),
    (_edit("warm_instrument_authority", "hashed_bytes", True),
     "invalid_or_missing:warm_instrument_authority.hashed_bytes"),
    (_edit("schedule_store", "bytes", float("inf")), "invalid_or_missing:schedule_store.bytes"),
    (_edit("schedule_store", "receipts", 3.5), "invalid_or_missing:schedule_store.receipts"),
    (_edit("warm_instrument_authority", "summary_hit_dates", 5), "more_summary_hits_than_date_dirs"),
    (_edit("warm_controller_readback", "elapsed_s", None), "invalid_or_missing:warm_controller_readback.elapsed_s"),
    (_edit("warm_controller_readback", "rss_mb", None), "invalid_or_missing:warm_controller_readback.rss_mb"),
    (_extra_stage(rss_mb="3297"), "invalid_or_missing:evidence_repository.rss_mb"),
    (_extra_stage(rss_before_mb=None), "invalid_or_missing:evidence_repository.rss_before_mb"),
    (_extra_stage(elapsed_s=-1), "invalid_or_missing:evidence_repository.elapsed_s"),
    (_extra_stage(stage=None), "invalid_stage_name"),
    (_extra_stage(stage=""), "invalid_stage_name"),
    (_edit("runtime", "scope", None), "invalid_scope"),
    (lambda lines: [*lines, {**lines[-1], "scope": "extra"}], "invalid_scope"),
    (_edit("runtime", "process_age_s", None), "log_not_bound_to_start"),
    (_edit("runtime", "process_age_s", 41.0), "app_ready_younger_than_runtime"),
])
def test_missing_repeated_interleaved_or_invalid_evidence_is_unproven(tmp_path, change, reason):
    _write(tmp_path, "a", _lines())
    lines = change(_lines())
    directory = tmp_path / "b"
    _write(tmp_path, "b", [x for x in lines if isinstance(x, dict) and "process_age_s" not in x], started=EPOCH + 3600)
    log = []
    for line in lines:
        if isinstance(line, str):
            log.append(line)
            continue
        age = line.get("process_age_s")
        at = EPOCH + 3600 + (age if age is not None else 40.5 if line.get("scope") else 0.5)
        log.append(f"{_iso(at)} {json.dumps(line)}")
    (directory / "startup.log").write_text("\n".join(log))
    report = judge.evaluate(tmp_path, image_id=IMAGE)
    assert report["status"] == "unproven" and report["exit_code"] == 1
    assert f"b:{reason}" in report["reasons"]


@pytest.mark.parametrize("missing", ["identity.json", "startup.log"])
def test_a_missing_receipt_file_is_unproven(tmp_path, missing):
    _two(tmp_path)
    (tmp_path / "b" / missing).unlink()
    report = judge.evaluate(tmp_path, image_id=IMAGE)
    assert report["status"] == "unproven" and report["denominator"]["starts_judged"] == 2


def test_log_without_docker_timestamps_is_not_bound_to_the_start(tmp_path):
    _two(tmp_path)
    log = tmp_path / "b" / "startup.log"
    log.write_text("".join(x[x.index("{"):] + "\n" for x in log.read_text().splitlines()))
    assert "b:log_not_bound_to_start" in judge.evaluate(tmp_path, image_id=IMAGE)["reasons"]


@pytest.mark.parametrize("kwargs,check,status", [
    ({"app_s": 90.0}, "app_ready_time", "passed"),
    ({"app_s": 90.001}, "app_ready_time", "failed"),
    ({"rss": 3200.0}, "startup_rss", "passed"),
    ({"rss": 3200.1}, "startup_rss", "failed"),
    ({"hashed": 4096}, "unchanged_data_rehash", "failed"),
    ({"hashed": 4096, "files_read": 2}, "unchanged_data_rehash", "unproven"),
    ({"files_read": 2}, "unchanged_data_rehash", "passed"),
    ({"summary": "missing"}, "unchanged_data_rehash", "unproven"),
])
def test_both_sides_of_each_threshold(tmp_path, kwargs, check, status):
    report = _two(tmp_path, second=_lines(**kwargs))
    assert report["checks"][check] == status
    assert report["status"] == status and report["exit_code"] == (0 if status == "passed" else 1)


def test_a_non_required_stage_is_accepted_and_its_rss_is_judged(tmp_path):
    report = _two(tmp_path, second=_extra_stage(rss_mb=3297.0)(_lines()))
    assert report["reasons"] == [] and report["starts"][1]["max_rss_mb"] == 3297.0
    assert report["status"] == report["checks"]["startup_rss"] == "failed"


def _restamp(path: Path, chosen, stamp) -> None:
    rows = [row.partition(" ") for row in path.read_text().splitlines()]
    path.write_text("".join(
        (f"{stamp(at)} {body}" if chosen(json.loads(body)) else f"{at} {body}") + "\n" for at, _, body in rows))


@pytest.mark.parametrize("stamp,reason", [
    (lambda at: _iso(EPOCH + 40.0), "b:line_outside_the_start"),  # an hour before this start
    (lambda at: _iso(EPOCH + 7200.0), "b:line_outside_the_start"),  # after this start was ready
    (lambda at: "", "b:log_not_bound_to_start"),
])
def test_stage_lines_spliced_from_another_start_are_rejected(tmp_path, stamp, reason):
    _two(tmp_path)
    _restamp(tmp_path / "b" / "startup.log", lambda line: line.get("scope") != "app_ready", stamp)
    report = judge.evaluate(tmp_path, image_id=IMAGE)
    assert report["status"] == "unproven" and reason in report["reasons"]


def test_a_runtime_total_from_another_start_is_rejected(tmp_path):
    _two(tmp_path)
    _restamp(tmp_path / "b" / "startup.log", lambda line: line.get("scope") == "runtime",
             lambda at: _iso(EPOCH + 3600 + 20.0))
    assert "b:log_is_from_another_start" in judge.evaluate(tmp_path, image_id=IMAGE)["reasons"]


def _authority(**values):
    lines = _lines()
    next(x for x in lines if x.get("stage") == "warm_instrument_authority").update(values)
    return lines


@pytest.mark.parametrize("values,status", [
    ({"summary_hit_dates": 0}, "unproven"),  # an empty summary loaded
    ({"date_dirs": 0, "summary_hit_dates": 0}, "unproven"),
    ({"hashed_files": 1}, "failed"),
    ({"hashed_files": 1, "files_read": 1}, "unproven"),
    ({"hashed_bytes": 9}, "failed"),
    ({"summary_hit_dates": 1, "files_read": 1}, "passed"),  # one new date arrived
])
def test_a_later_start_must_show_unchanged_data_was_skipped(tmp_path, values, status):
    report = _two(tmp_path, second=_authority(**values))
    assert report["reasons"] == []
    assert report["status"] == report["checks"]["unchanged_data_rehash"] == status


def test_identity_is_compared_without_surrounding_space(tmp_path):
    report = _two(tmp_path, started=EPOCH, container="c1 ", image=f" {IMAGE}")
    assert "same_start_given_twice" in report["reasons"] and report["starts"][1]["container_id"] == "c1"


def test_an_unreadable_start_time_is_named_even_without_a_log(tmp_path):
    _two(tmp_path)
    identity = tmp_path / "b" / "identity.json"
    identity.write_text(json.dumps({**json.loads(identity.read_text()), "started_at": "yesterday"}))
    (tmp_path / "b" / "startup.log").unlink()
    assert "b:invalid_identity:started_at" in judge.evaluate(tmp_path, image_id=IMAGE)["reasons"]


def test_an_unidentified_image_is_judged_in_every_part_of_the_report(tmp_path):
    report = _two(tmp_path, image="")
    assert [start["judged"] for start in report["starts"]] == [True, True]
    assert [(v["image_id"], v["judged"]) for v in report["versions"]] == [(IMAGE, True), (None, True)]
    assert report["denominator"]["starts_judged"] == 2


@pytest.mark.parametrize("app_s,status,code", [(40.0, "passed", 0), (91.0, "failed", 1)])
def test_the_command_run_as_documented(tmp_path, app_s, status, code):
    _two(tmp_path, second=_lines(app_s=app_s))
    done = subprocess.run(
        [sys.executable, "-I", str(REPO / "acceptance" / "source_ingest_cold_start.py"), str(tmp_path),
         "--image-id", IMAGE, "--revision", SHA], capture_output=True, text=True, timeout=60)
    assert done.returncode == code, done.stderr
    report = json.loads(done.stdout)
    assert (report["schema_version"], report["status"], report["exit_code"]) == (judge.SCHEMA, status, code)
    assert set(report) == {"schema_version", "status", "exit_code", "reasons", "checks", "thresholds",
                           "denominator", "versions", "starts", "not_proven_by_this_check"}
    assert set(report["checks"]) == set(judge.CHECKS)


def test_a_failed_stage_fails_even_when_app_ready_was_logged(tmp_path):
    report = _two(tmp_path, second=_edit("warm_latest_record", "error", "OSError")(_lines()))
    assert report["status"] == report["checks"]["stage_errors"] == "failed"


def test_an_observed_violation_stays_failed_when_other_evidence_is_missing(tmp_path):
    report = _two(tmp_path, second=_drop("schedule_store")(_lines(app_s=200.0)))
    assert report["status"] == "failed" and report["checks"]["startup_rss"] == "unproven"


def test_an_earlier_version_is_listed_apart_and_does_not_count(tmp_path):
    _write(tmp_path, "before", _lines(app_s=233.8), started=EPOCH - 9000, image=OLD_IMAGE, revision="0" * 40)
    report = _two(tmp_path)
    assert report["status"] == "passed"
    assert report["denominator"]["starts_given"] == 3 and report["denominator"]["starts_judged"] == 2
    assert [(v["image_id"], v["judged"], v["starts"]) for v in report["versions"]] == [
        (OLD_IMAGE, False, ["before"]), (IMAGE, True, ["a", "b"])]
    assert report["starts"][0]["totals"]["app_ready"]["total_s"] == 233.8


@pytest.mark.parametrize("kwargs,reason", [
    ({"image": OLD_IMAGE}, "fewer_than_two_distinct_starts"),
    ({"revision": "0" * 40}, "mixed_revisions"),
    ({"revision": ""}, "b:missing_identity:revision"),
    ({"image": ""}, "b:missing_identity:image_id"),
    ({"container": ""}, "b:missing_identity:container_id"),
])
def test_mixed_or_unidentified_versions_are_unproven(tmp_path, kwargs, reason):
    report = _two(tmp_path, **kwargs)
    assert report["status"] == "unproven" and reason in report["reasons"]


def test_no_receipts_is_unproven_and_the_command_exits_non_zero(tmp_path, capsys):
    assert judge.main([str(tmp_path / "absent"), "--image-id", IMAGE]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "unproven" and set(report["checks"].values()) == {"unproven"}


def _boot(data: Path, root: Path, name: str) -> None:
    """One real process start of the service module; keeps the lines it really writes."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SOURCE_", "PANTHEON_", "MARKET_SNAPSHOT")) and "DATABASE_URL" not in k}
    env.update(PYTHONPATH=str(REPO), SOURCE_INGEST_DATA_DIR=str(data))
    started = time.time()
    process = subprocess.Popen([sys.executable, "-c", "import services.source_ingestion.main"], cwd=data,
                               env=env, stderr=subprocess.PIPE, text=True)
    lines = []
    try:
        for line in process.stderr:  # stamped as read, like docker logs --timestamps
            lines.append(f"{_iso(time.time())} {line}")
        assert process.wait(timeout=60) == 0, "".join(lines)
    finally:
        process.kill()
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "identity.json").write_text(json.dumps(
        {"container_id": "c1", "started_at": _iso(started), "image_id": IMAGE, "revision": SHA}))
    (directory / "startup.log").write_text("".join(lines))


def test_real_startup_output_of_two_processes_after_a_summary_upgrade(tmp_path):
    data, receipts = tmp_path / "data", tmp_path / "receipts"
    for day in ("2026-01-05", "2026-01-06"):
        directory = data / "market_data_store" / "normalized" / "tw_price_daily" / f"date={day}"
        directory.mkdir(parents=True)
        (directory / "run-1.jsonl").write_text(json.dumps({"symbol": "2330.TWSE", "close": 1}) + "\n")
    (data / "ingest_schedule.jsonl").touch()  # hosted has this store; without it the stage logs no bytes
    time.sleep(2.1)  # a file changed less than 2 s ago is not trusted by identity
    _boot(data, tmp_path / "seed", "seed")
    summary = data / "instrument_authority_summary.json"
    document = json.loads(summary.read_text())
    document["schema_version"] = "source_ingest_instrument_authority_summary.v2"
    for entry in document["dates"].values():
        entry["files"] = [f[:3] for f in entry["files"]]
    summary.write_text(json.dumps(document))

    _boot(data, receipts, "first")
    _boot(data, receipts, "second")
    report = judge.evaluate(receipts, image_id=IMAGE, revision=SHA)

    assert report["reasons"] == [] and report["status"] == "passed", report
    first, second = report["starts"]
    assert first["summary"]["hashed_files"] == 2 and first["summary"]["hashed_bytes"] > 0
    assert second["summary"]["hashed_bytes"] == 0 and second["summary"]["files_read"] == 0
