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
    assert probe.audit(DAY, {"r": empty})["errors"] == ["no_gate_seconds"]


def reuse_only():
    # A demand's attempts are cumulative: receipts of its earlier searches ride along with this run's reuse.
    row = run("2026-12-23T02:00:00Z", "2026-12-23T02:00:05Z",
              ["2026-12-22T01:00:40Z", "2026-12-23T01:00:40Z"], "2026-12-23T02:00:06Z", reused=[0, 1])
    for index in (0, 1):  # as stored by the search: a reused receipt has no gate
        del row["template_search"]["attempts"][f"r{index}"]["gate"]
    row["template_search"]["attempts"]["undated"] = {"attempt_day": "2026-12-22"}
    row["template_search"]["templates_attempted"] = 0
    return row


def fresh():
    row = run("2026-12-23T01:00:00Z", "2026-12-23T01:00:10Z", ["2026-12-23T01:00:50Z"], "2026-12-23T01:01:00Z")
    row["template_search"]["templates_attempted"] = 1
    return row


def test_mixed_day_of_reuse_and_fresh_evaluation_passes():
    report = probe.audit(DAY, {"fresh": fresh(), "reuse": reuse_only()})
    assert report["errors"] == []
    assert [(r["run_id"], r["gate"], r["gate_to_done"]) for r in report["runs"]] == [
        ("fresh", [40.0], 10.0), ("reuse", [], None)]


def test_day_of_reuse_only_fails_with_no_gate_seconds():
    assert probe.audit(DAY, {"r": reuse_only()})["errors"] == ["no_gate_seconds"]


def test_new_attempt_without_gate_seconds_fails():
    counted = reuse_only()
    counted["template_search"]["templates_attempted"] = 1
    assert {"no_gate_measured": "bad"} in probe.audit(DAY, {"ok": fresh(), "bad": counted})["errors"]
    # Without the counter, an unreused receipt of this day that carries no gate time is enough.
    for receipt in ({"attempt_day": "2026-12-23"}, {"gate": {}}):
        uncounted = reuse_only()
        del uncounted["template_search"]["templates_attempted"]
        uncounted["template_search"]["attempts"]["new"] = receipt
        assert probe.audit(DAY, {"ok": fresh(), "bad": uncounted})["errors"] == [{"no_gate_measured": "bad"}]


def test_day_is_run_at_and_falls_back_to_created_at():
    closed = {"parameters": {"action_type": "template_search"}, "created_at": "2026-12-23T03:00:00Z",
              "template_search": {"reason": "demand_closed"}}
    crossed = fresh()
    crossed["created_at"] = "2026-12-22T23:59:50Z"
    next_day = run("2026-12-23T23:59:50Z", "2026-12-24T00:00:10Z", ["2026-12-24T00:09:00Z"], None)
    report = probe.audit(DAY, {"closed": closed, "crossed": crossed, "next_day": next_day})
    assert [r["run_id"] for r in report["runs"]] == ["closed", "crossed"]
    assert report["errors"] == []
    assert probe.audit(date(2026, 12, 22), {"closed": closed, "crossed": crossed})["runs"] == []


def test_main_exit_codes(tmp_path, capsys):
    good = {"r": run("2026-12-23T01:00:00Z", "2026-12-23T01:00:00Z", ["2026-12-23T01:00:30Z"], None)}
    (tmp_path / "research_runs.json").write_text(json.dumps(good))
    assert probe.main(["2026-12-23"], root=tmp_path) == 0
    assert json.loads(capsys.readouterr().out)["median_gate_seconds"] == 30.0
    assert probe.main(["2026-12-24"], root=tmp_path) == 1


def test_retry_keeps_failure_and_counts_each_gate_once():
    parent = fresh()
    parent["parameters"]["demand_id"] = "d"
    parent["status"] = "failed"
    parent["template_search"]["reason"] = "template_search_unavailable:persona_startup:gaierror"
    child = run("2026-12-23T01:01:10Z", "2026-12-23T01:00:10Z",
                ["2026-12-23T01:00:50Z", "2026-12-23T01:01:40Z"], "2026-12-23T01:01:45Z")
    child["parameters"]["demand_id"] = "d"
    for runs in ({"a": parent, "b": child}, {"b": parent, "a": child}):
        report = probe.audit(DAY, runs)
        assert report["gate_count"] == 2 and report["median_gate_seconds"] == 45
        assert report["errors"] == [{"failed_run": "a" if runs["a"] is parent else "b",
                                     "reason": parent["template_search"]["reason"]}]


def test_reports_legacy_unlinked_receipt_without_inventing_gate_seconds(tmp_path, capsys):
    (tmp_path / "research_runs.json").write_text(json.dumps({"ok": fresh()}))
    row = {"demand_id": "legacy", "discovery": {"template_search": {"attempts": {
        "held": {"attempt_day": DAY.isoformat(), "gate": {"gate_run_id": "g"}},
        "reuse": {"attempt_day": DAY.isoformat(), "reused_from": {}},
        "prior": {"attempt_day": "2026-12-22"}}}}}
    (tmp_path / "research_demands.json").write_text(json.dumps([row]))
    assert probe.main([DAY.isoformat()], root=tmp_path) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["gate_count"] == 1
    assert report["errors"] == [{"unlinked_fresh": "legacy", "count": 1}]
