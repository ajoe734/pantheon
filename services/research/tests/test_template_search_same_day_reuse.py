"""Cross-demand reuse, process memory projections, and receipt consumers."""
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.probe_template_search_same_day_reuse import audit
from services.registry.alpha_template import alpha_template_definition_checksum
from services.research import template_demand_search as search_module
from services.research.alpha_replication import admission
from services.research.tests.test_template_demand_search import BODY, _signal_context, entries, setup_search
from services.research.tests.test_research_orchestrator_http_service import _load_service_module


pytestmark = pytest.mark.usefixtures("isolated_search_memory")


@pytest.fixture
def pair(tmp_path):
    search, store, first, context = setup_search(tmp_path, run_budget=1)
    other = store.open("tenant-a", {**BODY, "persona_id": "other"})
    return search, first, other, context


def result(row):
    return row["discovery"]["template_search"]


def test_weekend_reentry_respects_dataset_identity_and_exhausted_family(tmp_path, monkeypatch):
    from unittest.mock import Mock

    now = datetime(2026, 12, 18, 10, 16, 44, tzinfo=timezone.utc)
    search, store, first, context = setup_search(tmp_path, now=lambda: now, run_budget=1, family_budget=2)
    evaluate = Mock(wraps=admission.evaluate_template_candidate)
    monkeypatch.setattr(admission, "evaluate_template_candidate", evaluate)

    def another(persona):
        return store.open("tenant-a", {**BODY, "persona_id": persona})

    source = result(search.run(first))
    (aid, fresh), = source["attempts"].items()
    family = fresh["family_id"]
    same = another("same")
    reused = result(search.run(same))
    copy, = reused["attempts"].values()
    assert copy["reused_from"] == {"demand_id": first["demand_id"], "attempt_id": aid,
                                    "gate_run_id": fresh["gate"]["gate_run_id"]}
    assert reused["templates_attempted"] == 0 and evaluate.call_count == 1

    context["dataset"]["dataset_id"] += "-revision"
    # A revised snapshot cannot reopen an already evaluated or reused template.
    for demand, prior in ((first, source), (same, reused)):
        repeat = result(search.run(demand))
        assert repeat["attempts"] == prior["attempts"] and repeat["templates_attempted"] == 0
    revised = result(search.run(another("revised")))
    receipt, = revised["attempts"].values()
    assert "reused_from" not in receipt and receipt["dataset_id"] != fresh["dataset_id"]
    assert revised["templates_attempted"] == 1 and evaluate.call_count == 2

    now += timedelta(days=3)
    exhausted = another("exhausted")
    for _ in range(2):
        row = search.run(exhausted)
        assert row["tried_families"] == [family]
        assert result(row)["excluded_by_reason"] == {"family_tried": 1}
        assert result(row)["attempts"] == {} and result(row)["templates_attempted"] == 0
    assert search.gate.get_family_total_trial_count(family) == evaluate.call_count == 2


def test_real_gate_reused_once_before_compile_and_compaction(pair, monkeypatch):
    search, first, other, context = pair
    original = search.run(first)
    (aid, fresh), = result(original)["attempts"].items()
    assert fresh["status"] == "insufficient_history"
    calls = []
    read = search.store.list
    monkeypatch.setattr(search.store, "list", lambda *args: calls.append(args) or read(*args))
    monkeypatch.setattr(search_module, "compile_template", lambda *a, **k: pytest.fail("compiled twice"))
    context["universe"].reverse()
    second = search.run(other)
    reused, = result(second)["attempts"].values()
    assert calls == [("tenant-a",)]
    assert reused["reused_from"] == {"demand_id": first["demand_id"], "attempt_id": aid,
                                     "gate_run_id": fresh["gate"]["gate_run_id"]}
    assert reused["status"] == fresh["status"] and 0 < len(reused["summary"]) <= 96
    assert not {"gate", "artifact", "family_trial_count"}.intersection(reused)
    assert len(json.dumps(reused)) <= len(json.dumps({k: v for k, v in fresh.items() if k != "gate"}))
    assert result(second)["templates_attempted"] == 0
    assert search.gate.get_family_total_trial_count(fresh["family_id"]) == 1
    assert result(search.run(other))["attempts"] == result(second)["attempts"]
    assert search.store._compact_attempts(original)
    assert not search.store._compact_attempts(second)
    assert result(original)["attempts"][aid]["attempt_day"] == reused["attempt_day"]


def test_reuse_does_not_spend_the_one_fresh_attempt(pair):
    search, first, other, context = pair
    search.run(first)
    context["templates"] = entries("qlib_alpha158:KMID", "qlib_alpha158:ROC5", "qlib_alpha158:RSV5")
    row = result(search.run(other))
    assert row["templates_attempted"] == 1 and row["reason"] == "run_budget_exhausted"
    reused, evaluated = row["attempts"].values()
    assert "reused_from" in reused and evaluated["template_id"] == "qlib_alpha158:ROC5"
    assert evaluated["family_trial_count"] == 1


@pytest.mark.parametrize("change", ["day", "dataset", "symbols", "checksum", "config", "compile", "closed", "tenant"])
def test_distinct_identity_requires_another_trial(pair, change, monkeypatch):
    search, first, other, context = pair
    search.run(first)
    if change == "day":
        tomorrow = search.store._now() + timedelta(days=1)
        monkeypatch.setattr(search.store, "_now", lambda: tomorrow)
        search.run(first)  # A new run_at must not re-date a cumulative attempt.
    elif change == "dataset":
        context["dataset"]["dataset_id"] += "-new"
    elif change == "symbols":
        context["universe"].pop()
    elif change == "checksum":
        entry = context["templates"][0]["entry"]
        template = entry["metadata"]["alpha_template"]
        template["name"] += " revised"
        entry["checksum"] = alpha_template_definition_checksum(template)
    elif change == "config":
        search.gate.config.min_oos_round_trips += 1
    elif change == "compile":
        monkeypatch.setattr(search_module, "_COMPILE_CONVENTION", ("next", "screen"))
    elif change == "closed":
        rows = search.store.list("tenant-a")
        rows[0]["status"] = "expired"
        search.store._save(rows)
    elif change == "tenant":
        other = search.store.open("tenant-b", BODY)
    row = result(search.run(other))
    assert row["templates_attempted"] == 1, row["reason"]
    receipt, = row["attempts"].values()
    assert "reused_from" not in receipt and receipt["family_trial_count"] == 2


@pytest.mark.parametrize("status", ["admitted", "needs_clarification", "rejected"])
def test_only_terminal_negative_is_reused(pair, status, monkeypatch):
    search, first, other, _ = pair
    evaluated = []

    def evaluate(**kwargs):
        evaluated.append(kwargs["artifact"]["artifact_id"])
        return SimpleNamespace(passed=status == "admitted", admission_status=SimpleNamespace(value=status),
                               to_dict=lambda: {"gate_run_id": "gate-test", "summary": "s" * 1000})

    monkeypatch.setattr(admission, "evaluate_template_candidate", evaluate)
    search.run(first)
    second, = result(search.run(other))["attempts"].values()
    if status == "rejected":
        assert len(evaluated) == 1 and len(second["summary"]) <= 96
    else:
        assert len(set(evaluated)) == 2 and second["family_trial_count"] == 2
        if status == "admitted":
            assert second["artifact"]["artifact_id"] == evaluated[-1]


@pytest.mark.parametrize("service_mib", [None, 145, 260])
def test_service_rss_is_required_and_added_to_the_child(pair, monkeypatch, service_mib):
    search, first, _, _ = pair
    mib = 1024**2
    search.service_statm_path = Path("/proc/123/statm")
    readings = {search.statm_path: 485 * mib,
                search.service_statm_path: None if service_mib is None else service_mib * mib}
    monkeypatch.setattr(search_module, "process_rss_bytes", readings.__getitem__)
    monkeypatch.setattr(search_module, "container_memory_limit_bytes", lambda *_: 1536 * mib)
    row = result(search.run(first))
    if service_mib == 145:
        assert row["templates_attempted"] == 1 and row["reason"] == "search_completed"
    else:
        label = "unreadable" if service_mib is None else str((485 + service_mib) * mib)
        assert not row["attempts"]
        assert row["reason"] == (
            f"template_search_unavailable:market_evaluation_over_memory:{label}+{640 * mib}:{1536 * mib}"
        )


@pytest.mark.parametrize("missing", ["rss", "limit", "over", "exact"])
def test_guard_boundary_and_unreadable_inputs(pair, missing, monkeypatch):
    search, first, _, _ = pair
    limit = 1000 * 1024**2
    rss = limit * 9 // 10 - search_module.SEARCH_COLD_BYTES
    monkeypatch.setattr(search_module, "process_rss_bytes",
                        lambda *_: None if missing == "rss" else rss + int(missing == "over"))
    monkeypatch.setattr(search_module, "container_memory_limit_bytes",
                        lambda *_: None if missing == "limit" else limit)
    row = result(search.run(first))
    if missing == "exact":
        assert row["templates_attempted"] == 1
    else:
        assert row["reason"].startswith("template_search_unavailable:market_evaluation_over_memory:")
        assert not row["attempts"] and row["refused_template_id"] == "qlib_alpha158:KMID"


def test_readers_and_utc_probe(pair, tmp_path, monkeypatch):
    from services.control_plane.bff.agora.servant import institutional_knowledge as knowledge
    from services.control_plane.bff.console_gap import alpha_factory
    from services.control_plane.bff.research.routes import tasks

    search, first, other, context = pair
    original = search.run(first)
    monkeypatch.setenv("ALPHA_REPLICATION_DATA_DIR", str(tmp_path / "alpha"))
    module = _load_service_module(data_dir=str(tmp_path / "service"))
    monkeypatch.setattr(module, "research_demand_store", search.store)
    monkeypatch.setattr(module, "_template_search_context", lambda _: context)
    params = {"action_type": "template_search", "demand_id": other["demand_id"],
              "tenant_id": "tenant-a", "persona_id": "other"}
    module.store.put_run({"run_id": "test", "parameters": params, "status": "queued"})
    with pytest.raises(module._RetrainFinished):
        module._execute_template_search("test", params)
    run = module.store.get_run("test")
    assert run["template_search"]["templates_attempted"] == 0
    assert module.list_alpha_replication_entries("tenant-a") == []
    row, = search.store.list("tenant-a", "other")
    assert tasks._project_demand(row, None)["last_template_search_reason"] == "search_completed"
    assert tasks._demand_join([run], {}, {})["attempt_count"] == 1  # one run
    assert not knowledge._is_positively_validated_research_record(row)
    assert knowledge._extract_validation_id_and_link(row, tenant_id="tenant-a")[0] == other["demand_id"]
    del run["template_search"]["templates_attempted"]
    assert alpha_factory._search_items([row], [run], {})[0]["templates_attempted"] == 0
    day = date.fromisoformat(result(row)["run_at"][:10])
    runs = {"test": {**run, "status": "completed"}, "again": run,
            "first": {"parameters": {**params, "demand_id": first["demand_id"]},
                      "status": "completed", "template_search": result(original)}}
    report = audit(day, runs, [original, row])
    assert report["errors"] == []
    family, = report["families"].values()
    assert family["trials_added"] == family["distinct_templates"] == 1
    assert len(report["demands"][other["demand_id"]]["reused"]) == 1
    result(row)["attempts"] = result(original)["attempts"]
    result(row)["reason"] = "template_search_unavailable:market_evaluation_over_memory:60+30:100"
    errors = audit(day, runs, [original, row])["errors"]
    assert any("duplicate" in error for error in errors)
    assert any("memory_refusal_within_limit" in error for error in errors)

def test_december_14_audit_fails_for_one_completion_and_four_real_memory_refusals():
    day = date(2026, 12, 14)
    runs, demands = {}, []
    for n in range(73, 78):
        did = f"d{n}"
        reason = ("run_budget_exhausted" if n == 73 else
                  "template_search_unavailable:market_evaluation_over_memory:1098907648+671088640:1610612736")
        search = {"run_at": "2026-12-14T10:05:00Z", "reason": reason}
        runs[f"rrun-20261214-{n:03}"] = {
            "parameters": {"action_type": "template_search", "demand_id": did},
            "status": "completed" if n == 73 else "failed", "template_search": search,
        }
        demands.append({"demand_id": did, "status": "open",
                        "created_at": "2026-12-13T10:00:00Z", "expires_at": "2027-01-12T10:00:00Z",
                        "discovery": {"template_search": search}})
    errors = audit(day, runs, demands)["errors"]
    refused = {f"d{n}" for n in range(74, 78)}
    assert {err["memory_refusal"] for err in errors if "memory_refusal" in err} == refused
    assert {err["no_completed_search"] for err in errors if "no_completed_search" in err} == refused


@pytest.mark.parametrize("reason", ["child_timeout", "child_signal:9", "child_exit:7",
                                    "market_evaluation_over_memory:unreadable+671088640:1610612736"])
def test_failed_search_is_not_masked_by_a_later_completion(reason):
    params = {"action_type": "template_search", "demand_id": "d"}
    runs = {"failed": {"parameters": params, "status": "failed", "created_at": "2026-12-14T10:00:00Z",
                       "rejection": {"detail": "template_search_unavailable:" + reason}},
            "ok": {"parameters": params, "status": "completed",
                   "template_search": {"run_at": "2026-12-14T12:00:00Z", "reason": "search_completed"}}}
    report = audit(date(2026, 12, 14), runs, [
        {"demand_id": "d", "status": "open",
         "created_at": "2026-12-13T10:00:00Z", "expires_at": "2027-01-12T10:00:00Z"},
        {"demand_id": "missing", "status": "open",
         "created_at": "2026-12-13T10:00:00Z", "expires_at": "2027-01-12T10:00:00Z"},
    ])
    assert {"no_completed_search": "missing"} in report["errors"]
    assert len(report["errors"]) == 2
    assert any(err.get("reason", "").endswith(reason) for err in report["errors"])


def _completed_run(demand_id, run_at):
    return {
        "parameters": {"action_type": "template_search", "demand_id": demand_id},
        "status": "completed",
        "template_search": {"run_at": run_at, "reason": "run_budget_exhausted"},
    }


def test_demand_created_after_day_is_not_due():
    later_id = "rd-49da96dd116b34d280f6"
    runs = {"rrun-ok": _completed_run("d-ok", "2026-12-23T10:05:00Z")}
    demands = [
        {"demand_id": "d-ok", "status": "open",
         "created_at": "2026-12-10T10:00:00Z", "expires_at": "2027-01-09T10:00:00Z",
         "satisfied_at": None},
        {"demand_id": later_id, "status": "open",
         "created_at": "2026-12-24T10:10:32Z", "expires_at": "2027-01-23T10:10:32Z",
         "satisfied_at": None},
    ]
    report = audit(date(2026, 12, 23), runs, demands)
    assert report["errors"] == []
    assert report["due_demands"] == ["d-ok"]
    assert report["not_due"] == {later_id: "created_on_or_after_day"}
    assert "D+1" in report["due_rule_leniency"]
    assert "closes on D without a run on D" in report["due_rule_leniency"]


def test_closed_demands_that_were_open_during_day_are_still_due():
    runs = {"rrun-ok": _completed_run("d-ok", "2026-12-23T10:05:00Z")}
    demands = [
        {"demand_id": "d-ok", "status": "open",
         "created_at": "2026-12-10T10:00:00Z", "expires_at": "2027-01-09T10:00:00Z",
         "satisfied_at": None},
        {"demand_id": "d-expired", "status": "expired",
         "created_at": "2026-11-24T10:00:00Z", "expires_at": "2026-12-24T10:00:00Z",
         "satisfied_at": None},
        {"demand_id": "d-satisfied", "status": "satisfied",
         "created_at": "2026-12-10T10:00:00Z", "expires_at": "2027-01-09T10:00:00Z",
         "satisfied_at": "2026-12-24T12:00:00Z"},
        # Intentionally stale status="open" to verify satisfied_at overrides expires_at and status is ignored.
        {"demand_id": "d-satisfied-on-day", "status": "open",
         "created_at": "2026-12-10T10:00:00Z", "expires_at": "2027-01-09T10:00:00Z",
         "satisfied_at": "2026-12-23T15:00:00Z"},
    ]
    report = audit(date(2026, 12, 23), runs, demands)
    assert report["due_demands"] == ["d-expired", "d-ok", "d-satisfied"]
    assert report["not_due"] == {"d-satisfied-on-day": "closed_before_day_end_without_run"}
    assert {"no_completed_search": "d-expired"} in report["errors"]
    assert {"no_completed_search": "d-satisfied"} in report["errors"]
    assert len(report["errors"]) == 2


def test_demand_expiring_on_day_is_due_iff_it_has_a_run_on_day():
    # Completed run on expiry day (rd-975bb89106f1c696a680 case).
    did_ok = "rd-975bb89106f1c696a680"
    runs_ok = {"rrun-20261222-104": _completed_run(did_ok, "2026-12-22T10:05:00Z")}
    demands_ok = [
        {"demand_id": did_ok, "status": "expired",
         "created_at": "2026-11-22T13:39:48Z", "expires_at": "2026-12-22T13:39:48Z",
         "satisfied_at": None},
    ]
    report_ok = audit(date(2026, 12, 22), runs_ok, demands_ok)
    assert report_ok["errors"] == []
    assert report_ok["due_demands"] == [did_ok]
    assert report_ok["not_due"] == {}

    # Memory refusal on expiry day (rd-796e24e24bf2055d3c42 case).
    did_refused = "rd-796e24e24bf2055d3c42"
    refusal = "template_search_unavailable:market_evaluation_over_memory:1098907648+671088640:1610612736"
    runs_refused = {
        "rrun-20261224-112": {
            "parameters": {"action_type": "template_search", "demand_id": did_refused},
            "status": "failed",
            "template_search": {"run_at": "2026-12-24T10:06:30Z", "reason": refusal},
        },
    }
    demands_refused = [
        {"demand_id": did_refused, "status": "expired",
         "created_at": "2026-11-24T10:08:37Z", "expires_at": "2026-12-24T10:08:37Z",
         "satisfied_at": None},
    ]
    report_refused = audit(date(2026, 12, 24), runs_refused, demands_refused)
    assert report_refused["due_demands"] == [did_refused]
    assert report_refused["not_due"] == {}
    assert {"no_completed_search": did_refused} in report_refused["errors"]
    assert any(err.get("memory_refusal") == did_refused for err in report_refused["errors"])

    # Expiring on day without any run on that day is not due.
    runs_no_run = {"rrun-ok": _completed_run("d-ok", "2026-12-24T10:05:00Z")}
    demands_no_run = [
        {"demand_id": "d-ok", "status": "open",
         "created_at": "2026-12-10T10:00:00Z", "expires_at": "2027-01-09T10:00:00Z",
         "satisfied_at": None},
        {"demand_id": "d-expired-no-run", "status": "expired",
         "created_at": "2026-11-24T10:08:37Z", "expires_at": "2026-12-24T10:08:37Z",
         "satisfied_at": None},
    ]
    report_no_run = audit(date(2026, 12, 24), runs_no_run, demands_no_run)
    assert report_no_run["errors"] == []
    assert "d-expired-no-run" not in report_no_run["due_demands"]
    assert report_no_run["not_due"] == {"d-expired-no-run": "closed_before_day_end_without_run"}


def test_demand_created_on_day_before_cycle_is_due_next_day():
    demands = [
        {"demand_id": "d-ok", "status": "open",
         "created_at": "2026-12-10T10:00:00Z", "expires_at": "2027-01-09T10:00:00Z",
         "satisfied_at": None},
        {"demand_id": "d-morning", "status": "open",
         "created_at": "2026-12-23T08:30:00Z", "expires_at": "2027-01-22T08:30:00Z",
         "satisfied_at": None},
    ]
    report_d = audit(date(2026, 12, 23), {"rrun-ok": _completed_run("d-ok", "2026-12-23T10:05:00Z")}, demands)
    assert report_d["errors"] == []
    assert report_d["due_demands"] == ["d-ok"]
    assert report_d["not_due"] == {"d-morning": "created_on_or_after_day"}

    report_next = audit(date(2026, 12, 24), {"rrun-ok": _completed_run("d-ok", "2026-12-24T10:05:00Z")}, demands)
    assert report_next["due_demands"] == ["d-morning", "d-ok"]
    assert report_next["not_due"] == {}
    assert report_next["errors"] == [{"no_completed_search": "d-morning"}]


def test_undated_demand_reports_error_without_status_fallback():
    runs = {"rrun-ok": _completed_run("d-ok", "2026-12-23T10:05:00Z")}
    demands = [
        {"demand_id": "d-ok", "status": "open",
         "created_at": "2026-12-10T10:00:00Z", "expires_at": "2027-01-09T10:00:00Z",
         "satisfied_at": None},
        {"demand_id": "d-no-created", "status": "open",
         "expires_at": "2027-01-22T00:00:00Z"},
        {"demand_id": "d-no-close", "status": "open",
         "created_at": "2026-12-10T00:00:00Z"},
    ]
    report = audit(date(2026, 12, 23), runs, demands)
    assert {"undated_demand": "d-no-created"} in report["errors"]
    assert {"undated_demand": "d-no-close"} in report["errors"]
    assert not any("no_completed_search" in err for err in report["errors"] if isinstance(err, dict))
    assert report["due_demands"] == ["d-ok"]
    assert report["not_due"] == {}


def test_timing_probe_reports_the_evaluations_of_each_run(pair):
    from scripts.probe_template_search_timing import audit as timing_audit

    search, first, _, context = pair
    search.run_budget = 3
    context["templates"] = entries("qlib_alpha158:KMID", "qlib_alpha158:ROC5", "qlib_alpha158:RSV5")
    record = result(search.run(first))
    run = {"parameters": {"action_type": "template_search"}, "created_at": record["run_at"],
           "template_search": record}
    day = date.fromisoformat(record["run_at"][:10])
    row, = timing_audit(day, {"r": run})["runs"]
    assert (row["evaluations"], len(row["gate"]), row["reason"]) == (3, 3, "search_completed")
    del record["templates_attempted"]
    row, = timing_audit(day, {"r": run})["runs"]
    assert row["evaluations"] == 3


def test_timing_probe_rechecks_real_gate_once_across_retries_and_reuse(pair, tmp_path, capsys):
    from scripts.probe_template_search_timing import main

    search, first, other, context = pair
    context.update(_signal_context(history_days=None))
    context["templates"] = entries("qlib_alpha158:KMID")
    record = result(search.run(first))
    receipt, = record["attempts"].values()
    assert receipt["status"] == "rejected"
    reused = result(search.run(other))
    assert reused["templates_attempted"] == 0 and "reused_from" in next(iter(reused["attempts"].values()))
    runs = {name: {"parameters": {"action_type": "template_search", "demand_id": demand["demand_id"]},
                   "template_search": data}
            for name, demand, data in (("first", first, record), ("retry", first, record), ("reuse", other, reused))}
    path = tmp_path / "research_runs.json"
    args = [record["run_at"][:10], "--verify-backtests"]
    path.write_text(json.dumps(runs))
    assert main(args, root=tmp_path) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["backtests"] == {"verified": 1, "decisions_checked": 7, "performance_groups": 1,
                                   "largest_group": 1, "groups_by_demand": {first["demand_id"]: 1}}
    assert json.loads(path.read_text()) == runs
    detail = next(r["details"] for r in receipt["gate"]["results"] if r["criterion_id"] == "real_backtest_validation")
    detail["checks"]["oos_sharpe_positive_after_costs"] = not detail["checks"]["oos_sharpe_positive_after_costs"]
    path.write_text(json.dumps(runs))
    assert main(args, root=tmp_path) == 1
    assert json.loads(capsys.readouterr().out)["errors"][0]["reason"] == "daily gate decisions disagree"


def test_failed_persona_and_daily_overrun_are_visible_after_retry():
    run = _completed_run("d", "2026-12-23T10:05:00Z")
    reason = "template_search_unavailable:persona_startup:gaierror"
    failed = {**run, "status": "failed", "template_search": {**run["template_search"], "reason": reason}}
    run["template_search"]["attempts"] = {
        str(i): {"attempt_day": "2026-12-23", "template_id": str(i), "dataset_id": "market", "family_id": "f"}
        for i in range(11)}
    errors = audit(date(2026, 12, 23), {"parent": failed, "child": run}, [])["errors"]
    assert {"search_unavailable": "d", "reason": reason, "template_id": None} in errors
    assert {"daily_budget_exceeded": "d", "count": 11} in errors
