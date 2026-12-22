import json
from datetime import date

from scripts import probe_template_search_timing as probe

DAY = date(2026, 12, 23)


def run(created, run_at, gates, done, reused=()):
    attempts = {f"a{i}": {"gate": {"timestamp": stamp}} for i, stamp in enumerate(gates)}
    attempts.update({f"r{i}": {"reused_from": "x", "gate": {"timestamp": "2026-12-23T00:00:00Z"}}
                     for i, _ in enumerate(reused)})
    return {"parameters": {"action_type": "template_search"}, "created_at": created,
            "completed_at": done, "template_search": {"run_at": run_at, "attempts": attempts}}


def test_reports_gate_seconds_and_passes_within_limits():
    runs = {"r1": run("2026-12-23T01:00:00Z", "2026-12-23T01:00:10Z",
                      ["2026-12-23T01:00:50Z", "2026-12-23T01:01:30Z"], "2026-12-23T01:01:40Z", reused=[0]),
            "other": {"parameters": {"action_type": "retrain"}, "created_at": "2026-12-23T01:00:00Z"},
            "old": run("2026-12-22T01:00:00Z", "2026-12-22T01:00:10Z", ["2026-12-22T01:09:00Z"], None)}
    report = probe.audit(DAY, runs)
    assert [r["run_id"] for r in report["runs"]] == ["r1"]
    row = report["runs"][0]
    assert (row["start_to_gate"], row["gate"], row["gate_to_done"]) == (10.0, [40.0, 40.0], 10.0)
    assert (report["median_gate_seconds"], report["max_gate_seconds"]) == (40.0, 40.0)
    assert report["errors"] == []


def test_fails_when_median_or_max_exceeds_limit():
    slow = run("2026-12-23T01:00:00Z", "2026-12-23T01:00:00Z",
               ["2026-12-23T01:01:40Z", "2026-12-23T01:03:20Z"], "2026-12-23T01:04:00Z")
    report = probe.audit(DAY, {"r": slow})
    assert report["median_gate_seconds"] == 100.0
    assert {"median_over": 60.0, "median": 100.0} in report["errors"]
    spike = run("2026-12-23T01:00:00Z", "2026-12-23T01:00:00Z",
                ["2026-12-23T01:00:10Z", "2026-12-23T01:00:20Z", "2026-12-23T01:03:20Z"], None)
    report = probe.audit(DAY, {"r": spike})
    assert report["median_gate_seconds"] == 10.0 and report["max_gate_seconds"] == 180.0
    assert {"max_over": 150.0, "max": 180.0} in report["errors"]


def test_no_runs_or_no_gates_is_not_a_pass():
    assert "no_template_search_runs" in probe.audit(DAY, {})["errors"]
    empty = run("2026-12-23T01:00:00Z", "2026-12-23T01:00:00Z", [], None)
    errors = probe.audit(DAY, {"r": empty})["errors"]
    assert {"no_gate_measured": "r"} in errors and "no_gate_seconds" in errors


def test_main_exit_codes(tmp_path, capsys):
    good = {"r": run("2026-12-23T01:00:00Z", "2026-12-23T01:00:00Z", ["2026-12-23T01:00:30Z"], None)}
    (tmp_path / "research_runs.json").write_text(json.dumps(good))
    assert probe.main(["2026-12-23"], root=tmp_path) == 0
    assert json.loads(capsys.readouterr().out)["median_gate_seconds"] == 30.0
    assert probe.main(["2026-12-24"], root=tmp_path) == 1
