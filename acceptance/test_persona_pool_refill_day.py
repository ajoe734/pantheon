"""Tests for acceptance/persona_pool_refill_day.py (PROBE-PERSONA-POOL-REFILL-CHAIN-20261209).

Packet and binding shapes follow what the owners write: services/persona/pool_autonomy_cycle.py
(act.receipts, act.discovery[].actions with only action/match_id/status) and
services/control-plane/bff/persona_pool_publisher.py (the runtime binding runs the envelope artifact).
"""
import io
import json
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from acceptance import persona_pool_refill_day as probe
from acceptance.discovery_pipeline_day import ReadFailed

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
SEED = "partial_seed_read:5000_seeds_seen_no_match_yet"
OK_SURFACE = {"status": "ok", "reason": None}
DEAD = {"status": "consultation_failed", "reason": "consultation_dead_lettered", "request_id": "rq-1"}


def packet(pid, day, *, version=18, demands=("rd-1",), count=0, short=("no_live_members",), decide=None,
           discovery=None, publication=None, receipts=None, status="completed", members=0):
    ts = int(datetime.fromisoformat(day + "T10:00:00+00:00").timestamp() * 1000)
    pool = {"status": status, "persona_id": pid, "observe": {"pool_version": version, "members": members},
            "orient": {"short_measures": list(short), "open_demands": list(demands), "candidate_count": count},
            "decide": decide or {"kind": "no_action", "reason": "demand_already_open_waiting_for_candidate"},
            "act": {"discovery": discovery if discovery is not None else
                    [{"demand_id": d, "matched": 0, "reason": SEED, "actions": []} for d in demands],
                    "receipts": receipts or [], "publication": publication or {"status": "unchanged"}}}
    return {"packet_id": f"{pid}-{day}", "tenant_id": "t1", "persona_ids": [pid],
            "producer": {"cron_run_at_ms": ts}, "pool_autonomy": pool}


def body(packets, status=None):
    return {"items": packets, "data": packets, "page_info": {"total": len(packets), "next_page_token": None},
            "meta": {"surfaces": {"ooda_packets": status or OK_SURFACE}}}


def bindings_body(rows, status=None):
    return {"data": rows, "meta": {"surfaces": {"runtime_binding_list": status or OK_SURFACE}}}


def run(packets, history=None, bindings=None, decisions=None):
    def history_fn(pid):
        if isinstance(history, Exception):
            raise history
        return history if history is not None else {"data": {"published": {}}}

    def decision_fn(did):
        if isinstance(decisions, Exception):
            raise decisions
        return decisions if decisions is not None else {"decision_id": did, "status": "queued"}
    return probe.judge(body(packets) if isinstance(packets, list) else packets, history_fn,
                       bindings if bindings is not None else bindings_body([]), NOW, decision_fn)


def stage(report, pid, name):
    persona = next(p for p in report["personas"] if p["persona_id"] == pid)
    return next(s for s in persona["stages"] if s["stage"] == name)


def candidate_cycles(pid="p1", member="art-1"):
    """A candidate appears 12-04; the persona consults, admits (applied) 12-08."""
    consult = {"route": probe.CONSULT_ROUTE, "action": "admit", "artifact_ref": member, "status": "consultation_opened",
               "request_id": "rq-1", "decision_id": "d-1"}
    admit = {"route": probe.ADMIT_ROUTE, "action": "admit", "status": "applied", "pool_version": 19,
             "consultation_memo_id": "memo-1"}
    cycles = [
        packet(pid, "2026-12-04", count=1, receipts=[consult]),
        packet(pid, "2026-12-08", count=1, receipts=[admit],
               decide={"kind": "admit_trial", "candidate": {"artifact_ref": member}}),
    ]
    for cycle in cycles:
        cycle["pool_autonomy"]["orient"]["registration_trace"] = {
            "tenant_id": "t1", "demands": {"rd-1": [
                {"status": "approved", "attempt_id": member, "registry_id": member, "candidate_ref": member,
                 "approval_decision_id": "apv-1", "baseline_ref": "apv-1"}]}}
    return cycles, {"data": {"published": {"19": {"pool_version": 19, "status": "published", "members": [{"artifact_ref": member}],
                                      "envelope_artifact_id": "env-1", "envelope_version": "v7"}}}}


def test_hosted_青禾_澄川_fails_on_stalled_stage():
    # 2026-12-08 and 2026-12-09 recorded hosted packets: 青禾 pool v18, 澄川 pool v17, demand open,
    # candidate_count 0, publication consultation dead-lettered on 12-09.
    packets = [packet(pid, day, version=version, publication=DEAD if day == "2026-12-09" else None)
               for pid, version in (("青禾", 18), ("澄川", 17)) for day in ("2026-12-08", "2026-12-09")]
    report = run(packets)
    assert report["verdict"] == "failed" and set(report["failed_personas"]) == {"青禾", "澄川"}
    for pid in ("青禾", "澄川"):
        persona = next(p for p in report["personas"] if p["persona_id"] == pid)
        assert persona["first_stalled_stage"] == "consultation"
        assert "consultation_dead_lettered" in persona["first_stalled_reason"]
        assert persona["evidence_ref"] == f"packet:{pid}-2026-12-09"
        assert stage(report, pid, "candidate_visible")["status"] == "pending"
        assert stage(report, pid, "published")["reason"] == "not_reached"
    assert probe.render(report).count("STALLED") == 2


def test_full_refill_passes():
    packets, history = candidate_cycles()
    binding = {"runtime_id": "rt-1", "status": "active", "artifact_id": "env-1", "artifact_version": "v7",
               "capital_pool_id": "cp-1", "deployment_mode": "paper"}
    report = run(packets, history, bindings_body([binding]))
    assert report["verdict"] == "passed", report
    persona = report["personas"][0]
    assert [s["stage"] for s in persona["stages"]][5] == "operator_decision"
    assert [s["status"] for s in persona["stages"]] == ["passed"] * 9


def test_running_matches_envelope_binding_not_member_ref():
    packets, history = candidate_cycles()
    member_row = {"runtime_id": "rt-9", "status": "active", "artifact_id": "art-1", "artifact_version": "v7"}
    report = run(packets, history, bindings_body([member_row]))
    assert stage(report, "p1", "running")["status"] == "failed"
    paused = {"runtime_id": "rt-1", "status": "paused", "artifact_id": "env-1", "artifact_version": "v7"}
    assert stage(run(packets, history, bindings_body([paused])), "p1", "running")["status"] == "pending"


def test_consultation_pending_receipt_is_not_admission():
    consult = {"route": probe.CONSULT_ROUTE, "action": "admit", "status": "consultation_pending", "request_id": "rq-1"}
    packets = [packet("p1", "2026-12-08", count=1, receipts=[consult],
                      decide={"kind": "admit_trial", "candidate": {"artifact_ref": "a"}}),
               packet("p1", "2026-12-09", count=1, receipts=[consult],
                      decide={"kind": "admit_trial", "candidate": {"artifact_ref": "a"}})]
    report = run(packets)
    assert stage(report, "p1", "consultation")["status"] == "pending"
    assert stage(report, "p1", "admitted")["status"] == "pending"
    assert report["verdict"] == "pending"
    stale = [packet("p1", d, count=1, receipts=[consult]) for d in ("2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09")]
    assert stage(run(stale), "p1", "consultation")["reason"].startswith("stalled:consultation_pending")


def test_refused_and_unavailable_admissions_are_not_admitted():
    for receipt in ({"route": probe.ADMIT_ROUTE, "action": "admit", "status": "refused", "reasons": ["candidate_correlated"]},
                    {"route": probe.ADMIT_ROUTE, "action": "admit", "status": "not_attempted",
                     "reason": "governed_dataset_unavailable:KeyError"}):
        report = run([packet("p1", "2026-12-09", count=1, receipts=[receipt],
                             decide={"kind": "admit_trial", "candidate": {"artifact_ref": "a"}})])
        assert stage(report, "p1", "admitted")["status"] == "pending"
        assert stage(report, "p1", "admitted")["reason"].startswith("admission_")
        assert report["verdict"] != "passed"
    days = ("2026-12-02", "2026-12-04", "2026-12-07", "2026-12-08")
    refused = {"route": probe.ADMIT_ROUTE, "action": "admit", "status": "refused", "reasons": ["candidate_correlated"]}
    report = run([packet("p1", d, count=1, receipts=[refused]) for d in days])
    assert stage(report, "p1", "admitted")["status"] == "failed"


def test_operator_state_needs_queued_decision_and_reads_it():
    base = {"route": probe.CONSULT_ROUTE, "action": "admit", "status": "operator_decision_required", "reason": "consultation_rejected"}
    queued = {**base, "operator_decision": {"decision_id": "op-1", "status": "queued"}}
    report = run([packet("p1", "2026-12-09", count=1, receipts=[queued])])
    assert stage(report, "p1", "consultation")["status"] == "passed"
    assert stage(report, "p1", "operator_decision")["status"] == "pending"
    assert stage(report, "p1", "operator_decision")["reason"] == "awaiting_operator"
    assert stage(report, "p1", "admitted")["status"] == "pending"
    queue_error = {**base, "queue_error": "ConnectError: down"}
    report = run([packet("p1", "2026-12-09", count=1, receipts=[queue_error])])
    assert stage(report, "p1", "operator_decision")["status"] == "failed"
    assert report["personas"][0]["first_stalled_stage"] == "operator_decision"
    unreadable = run([packet("p1", "2026-12-09", count=1, receipts=[queued])], decisions=ReadFailed("http_404"))
    assert stage(unreadable, "p1", "operator_decision")["reason"] == "unreadable:operator_decision:http_404"


def test_moving_chain_inside_budget_is_pending():
    report = run([packet("p1", "2026-12-08", count=0), packet("p1", "2026-12-09", count=1)])
    assert report["verdict"] == "pending" and report["failed_personas"] == []
    assert stage(report, "p1", "consultation")["status"] == "pending"


def test_demand_without_search_fails_past_budget():
    ok = [packet("p1", d, discovery=[]) for d in ["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09"]]
    report = run(ok)
    assert stage(report, "p1", "search_attempted")["reason"] == "stalled:no_search_attempt"
    assert report["verdict"] == "failed"
    assert run(ok[-3:])["verdict"] == "pending"


def test_registration_failure_repeated_is_stalled_without_reason_text():
    fail = [{"demand_id": "rd-1", "matched": 1, "reason": "m", "actions": [
        {"action": "register_candidate", "match_id": "m-1", "status": "failed"}]}]
    days = ["2026-12-02", "2026-12-04", "2026-12-07", "2026-12-08"]
    st = stage(run([packet("p1", d, discovery=fail) for d in days]), "p1", "registered")
    assert st["status"] == "failed" and st["reason"].startswith("stalled:registration_failed:register_candidate")
    assert st["values"]["reason_readable"] is False
    assert stage(run([packet("p1", d, discovery=fail) for d in days[-3:]]), "p1", "registered")["status"] == "pending"


@pytest.mark.parametrize("action", probe.TICKET_ACTIONS)
@pytest.mark.parametrize("count", [0, 1])
def test_ticket_and_unrelated_count_are_not_registration(action, count):
    discovery = [{"demand_id": "rd-1", "matched": 1, "actions": [
        {"action": action, "match_id": "m1", "status": "already_exists"}]}]
    rows = [packet("p1", day, count=count, discovery=discovery) for day in ("2026-12-02", "2026-12-08")]
    report = run(rows)
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["values"]["action"]["match_id"] == "m1"
    assert reg["reason"] == ("unreadable:registration_readback" if count else "stalled:search_only")
    assert stage(report, "p1", "candidate_visible")["status"] != "passed"


@pytest.mark.parametrize("change", [
    lambda t, a: t.update(tenant_id="foreign"),
    lambda t, a: t["demands"].update({"other": t["demands"].pop("rd-1")}),
    lambda t, a: a.update(attempt_id="foreign"),
    lambda t, a: a.update(candidate_ref="foreign"),
    lambda t, a: a.update(baseline_ref="foreign"),
    lambda t, a: a.update(approval_decision_id=""),
    lambda t, a: a.pop("candidate_ref"),
    lambda t, a: t["demands"]["rd-1"].append(a),
])
def test_mismatched_or_partial_trace_fails_closed(change):
    packets, _ = candidate_cycles()
    trace = packets[-1]["pool_autonomy"]["orient"]["registration_trace"]
    change(trace, trace["demands"]["rd-1"][0])
    report = run(packets)
    assert stage(report, "p1", "registered")["reason"] == "unreadable:registration_identity_mismatch"
    assert stage(report, "p1", "candidate_visible")["status"] != "passed"
    assert "foreign" not in json.dumps(report)


@pytest.mark.parametrize("count", [0, 1])
def test_registration_does_not_imply_candidate_sync(count):
    packets, _ = candidate_cycles()
    for row in packets:
        orient = row["pool_autonomy"]["orient"]
        orient["candidate_count"] = count
        orient["registration_trace"]["demands"]["rd-1"][0]["candidate_ref"] = None
    report = run(packets)
    assert stage(report, "p1", "registered")["status"] == "passed"
    assert stage(report, "p1", "candidate_visible")["reason"] == "registered_not_visible"
    assert report["verdict"] != "passed"


def test_no_visible_candidate_with_zero_count_or_unrelated_admission():
    packets, _ = candidate_cycles()
    packets[-1]["pool_autonomy"]["orient"]["candidate_count"] = 0
    assert stage(run(packets), "p1", "candidate_visible")["status"] == "failed"
    packets[-1]["pool_autonomy"]["orient"]["candidate_count"] = 1
    packets[-1]["pool_autonomy"]["decide"]["candidate"]["artifact_ref"] = "other"
    assert stage(run(packets), "p1", "admitted")["reason"] == "admission_candidate_mismatch"


def test_all_personas_have_reasons_in_state_probe_tail():
    rows = []
    for pid, outcome in (("p1", "registration_refused"), ("p2", "missing_readback"), ("p3", "approved")):
        for day in ("2026-12-02", "2026-12-08"):
            row = packet(pid, day)
            attempt = {"status": outcome, "attempt_id": "art-1"}
            if outcome == "approved":
                attempt.update(registry_id="art-1", candidate_ref=None, approval_decision_id="a", baseline_ref="a")
            row["pool_autonomy"]["orient"]["registration_trace"] = {
                "tenant_id": "t1", "demands": {"rd-1": [attempt]}}
            rows.append(row)
    tail = probe.render(run(rows))[-2000:]
    assert "STALLED p1 at registered reason=stalled:registration_refused" in tail
    assert "STALLED p2 at registered reason=unreadable:registration_readback" in tail
    assert "STALLED p3 at candidate_visible reason=stalled:registered_not_visible" in tail


def test_unreadable_stage_fails_never_skipped():
    packets, history = candidate_cycles()
    report = run(packets, history=ReadFailed("http_503"))
    st = stage(report, "p1", "published")
    assert st["status"] == "failed" and st["reason"] == "unreadable:publish_history:http_503"
    report = run(packets, history, bindings_body([{"status": "active", "artifact_id": "other"}]))
    assert stage(report, "p1", "running")["status"] == "failed"
    degraded = bindings_body([], {"status": "unavailable", "reason": "store_down"})
    assert "unreadable" in stage(run(packets, history, degraded), "p1", "running")["reason"]


def test_degraded_or_empty_packet_reads_fail():
    assert run(body([packet("p1", "2026-12-09")], {"status": "unavailable", "reason": "store_down"}))["verdict"] == "failed"
    assert run({"items": [packet("p1", "2026-12-09")]})["verdict"] == "failed"  # surface missing
    empty = run(body([]))
    assert empty["verdict"] == "failed" and "no_pool_cycle_packets" in empty["reason"]
    assert probe.judge(ReadFailed("http_500"), lambda p: {}, {}, NOW)["verdict"] == "failed"


def test_pool_not_short_is_out_of_scope():
    report = run([packet("p1", "2026-12-09", short=(), demands=(), members=2)])
    assert report["verdict"] == "passed" and report["out_of_scope"] == ["p1"] and report["personas"] == []


def test_no_short_measures_key_falls_back_to_member_count():
    def bare(members):
        pk = packet("p1", "2026-12-09", members=members)
        del pk["pool_autonomy"]["orient"]["short_measures"]
        return pk
    assert run([bare(0)])["personas"][0]["persona_id"] == "p1"
    assert run([bare(3)])["out_of_scope"] == ["p1"]


def test_weekday_cycles_skip_weekend():
    assert probe.weekday_cycles(date(2026, 12, 4), date(2026, 12, 7)) == 1


def test_check_reads_are_bounded():
    paths = []
    consult = {"route": probe.CONSULT_ROUTE, "action": "admit", "status": "operator_decision_required",
               "operator_decision": {"decision_id": "op-1"}}

    def fetch(path):
        paths.append(path)
        if "ooda/packets" in path:
            return body([packet("p1", "2026-12-09", count=1, receipts=[consult])])
        return bindings_body([]) if "runtime-bindings" in path else {"status": "queued"}
    probe.check(fetch, NOW)
    assert len(paths) <= 4 and any("evolution-decisions/op-1" in p for p in paths)


def test_large_packet_window_matches_single_read(monkeypatch):
    from services.control_plane.bff.control_loops.service import ControlLoopsService

    # The server returns both items and data. Only the last in-window row
    # proves the stalled demand. The next row must never affect the verdict.
    rows = [{"packet_id": f"other-{i}"} for i in range(201)]
    rows[0] = packet("a", "2026-12-09", discovery=[])
    rows[19] = packet("b", "2026-12-09", short=(), members=2)
    rows[20] = packet("b", "2026-12-09", publication=DEAD)
    rows[20]["packet_id"] = "older-same-day"
    rows[20]["producer"]["cron_run_at_ms"] -= 1000
    rows[180] = packet("c", "2026-12-08")
    rows[199] = packet("a", "2026-12-04", discovery=[])
    rows[200] = packet("excluded", "2026-12-03", publication=DEAD)
    for row in rows:
        row["case_file_view"] = {"text": "x" * (24 * 1024)}

    class Store:
        def list_ooda_packets(self, **filters):
            return rows

        def dataset_source(self, dataset):
            return "service"

    service = ControlLoopsService(read_store=Store())
    reads = []

    def offline(req, timeout):
        query = parse_qs(urlsplit(req.full_url).query)
        size = int(query["page_size"][0])
        token = query.get("page_token", [None])[0]
        page = service.list_ooda_packets(status=None, stage=None, strategy_id=None, runtime_id=None,
                                         evolution_program_id=None, page_token=token, page_size=size)
        raw = json.dumps(page).encode()
        reads.append((size, token, len(raw)))
        return io.BytesIO(raw)

    monkeypatch.setattr(urllib.request, "urlopen", offline)
    base = "https://offline.invalid"
    old = urllib.request.Request(base + "/bff/ooda/packets?page_size=200")
    with pytest.raises(ReadFailed, match="response_too_large"):
        probe._request(old)
    assert reads.pop()[2] > probe.MAX_RESPONSE_BYTES == 8 * 1024 * 1024

    def fetch_page(path, timeout):
        return probe._packet_page(urllib.request.Request(base + path), timeout)

    report = probe.check(lambda path: bindings_body([]), NOW, fetch_page=fetch_page)
    assert [(size, token) for size, token, _ in reads] == [
        (20, str(offset) if offset else None) for offset in range(0, 200, 20)]
    assert all(size < probe.MAX_RESPONSE_BYTES for _, _, size in reads)
    assert report == run(rows[:200])
    assert report["failed_personas"] == ["a"] and report["out_of_scope"] == ["b"]
    assert stage(report, "a", "search_attempted")["reason"] == "stalled:no_search_attempt"
    assert stage(report, "c", "demand_open")["evidence_ref"] == "packet:c-2026-12-08"


def two_pages():
    cycles, history = candidate_cycles()
    first = body([cycles[1]] + [{"id": f"other-{i}"} for i in range(19)])
    first["page_info"] = {"total": 21, "next_page_token": "20"}
    last = body([cycles[0]])
    last["page_info"]["total"] = 21
    return first, last, history


def test_short_last_page_completes_refill():
    first, last, history = two_pages()
    bindings = bindings_body([{"runtime_id": "rt-1", "status": "active", "artifact_id": "env-1",
                               "artifact_version": "v7"}])
    responses = {probe.PACKETS: first, probe.PACKETS + "&page_token=20": last,
                 probe.BINDINGS: bindings, probe.PUBLISH_HISTORY.format(persona_id="p1"): history}
    report = probe.check(responses.pop, NOW)
    assert not responses
    assert report["verdict"] == "passed"
    assert stage(report, "p1", "search_attempted")["values"]["attempts"] == 2
    assert stage(report, "p1", "demand_open")["values"]["since"] == "2026-12-04"


@pytest.mark.parametrize("corrupt", [
    lambda first, last: first.pop("page_info"),
    lambda first, last: first["page_info"].update(next_page_token=None),
    lambda first, last: first["page_info"].update(next_page_token="40"),
    lambda first, last: first["page_info"].update(next_page_token="0"),
    lambda first, last: last["page_info"].pop("next_page_token"),
    lambda first, last: last["page_info"].update(next_page_token="20"),
    lambda first, last: last["page_info"].update(total=22),
    lambda first, last: last["meta"].update(total=22),
    lambda first, last: last["items"].clear(),
    lambda first, last: last.update(data=[]),
    lambda first, last: last["items"][0].pop("packet_id"),
    lambda first, last: last["items"][0].update(packet_id=first["items"][0]["packet_id"]),
    lambda first, last: last["meta"]["surfaces"].update(ooda_packets={"status": "degraded"}),
    lambda first, last: last.pop("meta"),
])
def test_invalid_pagination_never_judges_partial_evidence(corrupt):
    first, last, _ = two_pages()
    corrupt(first, last)
    responses = {probe.PACKETS: first, probe.PACKETS + "&page_token=20": last}
    report = probe.check(responses.pop, NOW)
    assert report["failed_personas"] == ["*"] and report["verdict"] == "failed"
    assert report["personas"] == [] and report["reason"].startswith("unreadable:")


@pytest.mark.parametrize("failure", ["http_503", "response_too_large", "response_not_json", "packet_deadline_exceeded"])
def test_later_page_errors_and_shared_deadline(monkeypatch, failure):
    first, last, _ = two_pages()
    elapsed = 0
    timeouts = []

    def offline(req, timeout):
        nonlocal elapsed
        timeouts.append(timeout)
        if req.selector == probe.PACKETS:
            elapsed += 12
            return io.BytesIO(json.dumps(first).encode())
        assert req.selector == probe.PACKETS + "&page_token=20"
        if failure == "http_503":
            raise urllib.error.HTTPError(req.full_url, 503, "private detail", {}, None)
        if failure == "response_too_large":
            return io.BytesIO(b"x" * (probe.MAX_RESPONSE_BYTES + 1))
        if failure == "response_not_json":
            return io.BytesIO(b"private detail")
        elapsed += 19
        return io.BytesIO(json.dumps(last).encode())

    def fetch_page(path, timeout):
        return probe._packet_page(urllib.request.Request("https://offline.invalid" + path), timeout)

    monkeypatch.setattr(urllib.request, "urlopen", offline)
    monkeypatch.setattr(probe, "monotonic", lambda: elapsed)
    report = probe.check(pytest.fail, NOW, fetch_page=fetch_page)
    assert timeouts == [30, 18]
    assert report["verdict"] == "failed" and report["personas"] == []
    assert report["reason"] == f"unreadable:ooda_packets:{failure}"


def test_main_skips_without_env(monkeypatch):
    for name in probe.REQUIRED:
        monkeypatch.delenv(name, raising=False)
    assert probe.main() == 77
