"""Tests for acceptance/persona_pool_refill_day.py (PROBE-PERSONA-POOL-REFILL-CHAIN-20261209)."""
from datetime import datetime, timezone

import pytest

from acceptance import persona_pool_refill_day as probe
from acceptance.discovery_pipeline_day import ReadFailed

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
DAYS = ["2026-12-07", "2026-12-08", "2026-12-09"]
SEED = "partial_seed_read:5000_seeds_seen_no_match_yet"


def packet(pid, day, *, demands=("rd-1",), count=0, short=("no_live_members",), decide=None, discovery=None,
           publication=None, status="completed"):
    ts = int(datetime.fromisoformat(day + "T10:00:00+00:00").timestamp() * 1000)
    pool = {"status": status, "persona_id": pid, "observe": {"pool_version": 18, "members": 0},
            "orient": {"short_measures": list(short), "open_demands": list(demands), "candidate_count": count},
            "decide": decide or {"kind": "no_action", "reason": "demand_already_open_waiting_for_candidate"},
            "act": {"discovery": discovery if discovery is not None else
                    [{"demand_id": d, "matched": 0, "reason": SEED, "actions": []} for d in demands],
                    "publication": publication or {"status": "unchanged"}}}
    return {"packet_id": f"{pid}-{day}", "persona_ids": [pid], "producer": {"cron_run_at_ms": ts}, "pool_autonomy": pool}


def hosted(pid="青禾"):
    dead = {"status": "consultation_failed", "reason": "consultation_dead_lettered", "request_id": "rq-1"}
    return [packet(pid, d, publication=dead if d == DAYS[-1] else None) for d in DAYS + ["2026-12-10"][:0]]


def fetcher(history=None, bindings=None, packets=None):
    def history_fn(pid):
        if isinstance(history, Exception):
            raise history
        return history if history is not None else {"data": {"published": {}}}
    return history_fn


def run(packets, history=None, bindings=None):
    return probe.judge({"items": packets}, fetcher(history), bindings if bindings is not None else {"data": []}, NOW)


def stage(report, pid, name):
    persona = next(p for p in report["personas"] if p["persona_id"] == pid)
    return next(s for s in persona["stages"] if s["stage"] == name)


def test_hosted_青禾_澄川_fails_on_stalled_stage():
    packets = [packet(p, d, publication={"status": "consultation_failed", "reason": "consultation_dead_lettered"}
                      if d == DAYS[-1] else None) for p in ("青禾", "澄川") for d in ["2026-12-03", "2026-12-04"] + DAYS]
    report = run(packets)
    assert report["verdict"] == "failed" and set(report["failed_personas"]) == {"青禾", "澄川"}
    persona = report["personas"][0]
    assert persona["first_stalled_stage"] == "candidate_visible"
    assert SEED.split(":")[0] in persona["first_stalled_reason"]
    assert persona["evidence_ref"].startswith("packet:")
    assert stage(report, "青禾", "consultation")["status"] == "failed"
    assert "dead_lettered" in stage(report, "青禾", "consultation")["reason"]
    assert stage(report, "青禾", "published")["reason"] == "not_reached"


def test_full_refill_passes():
    member = "art-1"
    base = [packet("p1", "2026-12-03"), packet("p1", "2026-12-04", count=1)]
    admit = packet("p1", "2026-12-07", count=1, decide={"kind": "admit_trial", "candidate_ref": member})
    packets = base + [admit]
    # the pool stays short in the packet that admitted; the next shows what runs
    history = {"data": {"published": {"19": {"pool_version": 19, "status": "published",
                                              "members": [{"artifact_ref": member}], "envelope_artifact_id": "env-1"}}}}
    bindings = {"data": [{"runtime_id": "rt-1", "status": "running", "persona_id": "p1", "artifact_ref": member}]}
    report = run(packets, history, bindings)
    assert report["verdict"] == "passed", report
    assert [s["status"] for s in report["personas"][0]["stages"]] == ["passed"] * 8


def test_moving_chain_inside_budget_is_pending():
    packets = [packet("p1", "2026-12-08", count=0), packet("p1", "2026-12-09", count=1,
                                                              decide={"kind": "no_action", "reason": "x"})]
    report = run(packets)
    assert report["verdict"] == "pending" and report["failed_personas"] == []
    assert stage(report, "p1", "consultation")["status"] == "pending"


def test_demand_without_search_fails_past_budget():
    ok = [packet("p1", d, discovery=[]) for d in ["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09"]]
    report = run(ok)
    assert stage(report, "p1", "search_attempted")["reason"] == "stalled:no_search_attempt"
    assert report["verdict"] == "failed"
    assert run(ok[-2:])["verdict"] == "pending"


def test_registration_failure_repeated_is_stalled():
    fail = [{"demand_id": "rd-1", "matched": 1, "reason": "m", "actions": [
        {"action": "register", "status": "failed", "reason": "ConnectError: governance url missing"}]}]
    packets = [packet("p1", d, discovery=fail) for d in ["2026-12-04", "2026-12-07", "2026-12-08"]]
    report = run(packets)
    st = stage(report, "p1", "registered")
    assert st["status"] == "failed" and "stalled:registration_failure_ConnectError" in st["reason"]
    assert run(packets[-2:])["verdict"] == "pending"


def test_unreadable_stage_fails_never_skipped():
    member = "art-1"
    packets = [packet("p1", "2026-12-04", count=1),
               packet("p1", "2026-12-07", count=1, decide={"kind": "admit_trial", "candidate_ref": member})]
    report = run(packets, history=ReadFailed("http_503"))
    st = stage(report, "p1", "published")
    assert st["status"] == "failed" and st["reason"] == "unreadable:publish_history:http_503"
    published = {"data": {"published": {"19": {"pool_version": 19, "status": "published", "members": [{"artifact_ref": member}]}}}}
    report = run(packets, published, {"data": [{"status": "running"}]})
    assert stage(report, "p1", "running")["status"] == "failed"
    assert "unreadable" in stage(report, "p1", "running")["reason"]


def test_operator_state_without_decision_read_fails():
    pub = {"status": "operator_pending", "operator_decision_id": "od-1"}
    report = run([packet("p1", "2026-12-09", count=1, publication=pub)])
    assert stage(report, "p1", "consultation")["reason"].startswith("unreadable:no_bff_read")


def test_unreadable_packets_fail():
    report = probe.judge(ReadFailed("http_500"), fetcher(), {}, NOW)
    assert report["verdict"] == "failed" and "unreadable:ooda_packets" in report["reason"]


def test_pool_not_short_is_out_of_scope():
    report = run([packet("p1", "2026-12-09", short=(), demands=())])
    assert report["verdict"] == "passed" and report["out_of_scope"] == ["p1"] and report["personas"] == []


def test_weekday_cycles_skip_weekend():
    from datetime import date
    assert probe.weekday_cycles(date(2026, 12, 4), date(2026, 12, 7)) == 1


def test_check_reads_are_bounded():
    paths = []

    def fetch(path):
        paths.append(path)
        return {"items": [packet("p1", "2026-12-09")]} if "packets" in path else {"data": []}
    probe.check(fetch, NOW)
    assert len(paths) <= 3 and all(p.startswith(("/bff", "/api/v1/runtime-bindings")) for p in paths)


def test_main_skips_without_env(monkeypatch, capsys):
    for name in probe.REQUIRED:
        monkeypatch.delenv(name, raising=False)
    assert probe.main() == 77
