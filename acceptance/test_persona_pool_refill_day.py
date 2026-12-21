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
    assert reg["reason"] == "stalled:search_only"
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


# ---------------------------------------------------------------------------
# Deterministic end-to-end refill chain tests (P08).
# Strictly no numpy/pandas/vectorbt imports: CI Test sweep runs acceptance/
# with base requirements.txt + bff/feedback requirements only.
# ---------------------------------------------------------------------------

_TWSE_RECORDED_FIXTURE = (
    __import__("pathlib").Path(__file__).resolve().parents[1]
    / "services" / "research" / "tests" / "fixtures" / "persona_cycle_twse_daily_recorded.json"
)
_E2E_TENANT = "tenant-a"
_E2E_PERSONA = "persona-a"


def _recorded_twse_dataset_stdlib(symbols=("2330", "2883", "0050"), max_days=100):
    """Load recorded TWSE MI_INDEX daily bars with stdlib json only (no numpy/pandas/vectorbt)."""
    from services.research.template_demand_search import market_from_dataset

    payload = json.loads(_TWSE_RECORDED_FIXTURE.read_text(encoding="utf-8"))
    num = lambda value: float(value.replace(",", ""))
    aligned_days = [
        day for day in payload["days"]
        if all(sym in day["rows"] and "--" not in day["rows"][sym][:4] for sym in symbols)
    ]
    if max_days is not None:
        aligned_days = aligned_days[-max_days:]
    records = [
        {
            "instrument": sym + ".TWSE",
            "date": day["date"],
            "open": num(row[0]),
            "high": num(row[1]),
            "low": num(row[2]),
            "close": num(row[3]),
            "volume": num(row[4]),
            "traded_value": num(row[3]) * num(row[4]),
            "available_time": day["date"] + "T08:00:00Z",
        }
        for day in aligned_days
        for sym, row in day["rows"].items()
        if sym in symbols
    ]
    dataset = {
        "dataset_id": "recorded:twse:mi_index:20241111-20261112",
        "strategy_id": "pool-admission",
        "data_frequency": "daily",
        "source_dataset_refs": [d["source_url"] for d in aligned_days],
        "records": records,
    }
    pool_market = market_from_dataset(dataset)
    pool_market["includes_delisted"] = pool_market["includes_suspended"] = True
    dataset["candidate_pool_market"] = pool_market
    return dataset


class _RefillConsultationOwner:
    """Fixture for the consultation owner's HTTP boundary supporting trial & publication panels."""

    def __init__(self):
        self.requests, self.memos, self.transcripts, self.opened_by = {}, {}, [], []

    def factory(self, tenant_id=None, service_actor=None, **_):
        owner = self

        class _Client:
            def list_requests(self, *, target_type=None, target_id=None, status=None, tenant_id=None):
                return [
                    dict(r)
                    for r in owner.requests.values()
                    if (not target_type or r["target_type"] == target_type)
                    and (not target_id or r["target_id"] == target_id)
                ]

            def get_request(self, request_id, *, tenant_id=None):
                return dict(owner.requests[request_id]) if request_id in owner.requests else None

            def list_memos(self, *, request_id=None, status=None):
                return [
                    dict(m)
                    for m in owner.memos.values()
                    if (not request_id or m["request_id"] == request_id)
                    and (not status or m["status"] == status)
                ]

            def get_memo(self, memo_id):
                return dict(owner.memos[memo_id]) if memo_id in owner.memos else None

            def list_transcripts(self):
                return [dict(t) for t in owner.transcripts]

            def open_persona_panel(
                self, requirement, *, persona_id, trace_id, task=None,
                evidence_refs=None, request_id=None, tenant_id=None,
            ):
                assert requirement.initiator_persona_id == persona_id
                assert service_actor == f"persona:{persona_id}"
                assert request_id not in owner.requests, "duplicate consultation opened"
                owner.opened_by.append((requirement.decision_type, service_actor))
                owner.requests[request_id] = {
                    "request_id": request_id,
                    "tenant_id": tenant_id,
                    "status": "submitted",
                    "from_persona_id": persona_id,
                    "target_type": requirement.decision_type,
                    "target_id": requirement.decision_id,
                    "metadata": {"panel": requirement.to_panel_metadata()},
                    "trace_id": trace_id,
                }
                return {"request_id": request_id}

        return _Client()

    def publish_all_pending(self, target_type: str, recommendation: str = "approve") -> list[str]:
        published = []
        for req in list(self.requests.values()):
            if req["target_type"] != target_type or req["status"] == "published":
                continue
            participants = req["metadata"]["panel"]["participants"]
            self.transcripts.append({
                "request_id": req["request_id"],
                "events": [
                    {
                        "actor": {"actor_type": "persona", "actor_id": p["persona_id"]},
                        "event_type": "persona_contribution",
                        "content": {"recommendation": recommendation},
                        "evidence_refs": ["review:" + p["persona_id"]],
                    }
                    for p in participants
                ],
            })
            req["status"] = "published"
            memo_id = "memo-" + req["request_id"]
            self.memos[memo_id] = {
                "memo_id": memo_id,
                "request_id": req["request_id"],
                "status": "published",
                "target_type": req["target_type"],
                "target_id": req["target_id"],
                "recommendation": recommendation,
            }
            published.append(memo_id)
        return published


def _paginated_probe_check(packets_list, history_by_persona, bindings_rows, now):
    """Run probe.check through the real ControlLoopsService page_size=20 pagination."""
    from services.control_plane.bff.control_loops.service import ControlLoopsService

    class _PacketStore:
        def list_ooda_packets(self, **filters):
            return packets_list

        def dataset_source(self, dataset):
            return "service"

    service = ControlLoopsService(read_store=_PacketStore())

    def fetch(path):
        if path.startswith("/bff/ooda/packets"):
            parsed = urlsplit(path)
            qs = parse_qs(parsed.query)
            return service.list_ooda_packets(
                status=None, stage=None, strategy_id=None, runtime_id=None,
                evolution_program_id=None,
                page_token=qs.get("page_token", [None])[0],
                page_size=int(qs["page_size"][0]),
            )
        if path == probe.BINDINGS:
            return bindings_body(bindings_rows)
        if path.startswith("/bff/personas/") and path.endswith("/strategy-pool/publish-history"):
            pid = path.split("/")[3]
            return {"data": history_by_persona.get(pid, {"published": {}})}
        raise AssertionError(f"unexpected path: {path}")

    return probe.check(fetch, now)


def _build_refill_world(
    tmp_path,
    monkeypatch,
    *,
    symbols=("2330", "2883", "0050"),
    persona_id=_E2E_PERSONA,
    template_id="qlib_alpha158:KLEN",
    register_templates=True,
    match_id="psm-843f4e2a1fea8d3c",
    with_publisher=True,
):
    """Isolated real-owner refill harness without numpy/pandas/vectorbt."""
    import copy
    import importlib
    import threading
    import time
    from pathlib import Path
    from types import SimpleNamespace

    from services.control_plane.bff.persona_pool_publisher import (
        InMemoryPublishRecords,
        PersonaPoolPublisher,
    )
    from services.control_plane.bff.persona_provisioning_coordinator import (
        PersonaProvisioningCoordinator,
        deterministic_provisioning_ids,
    )
    from services.control_plane.bff.tests.test_persona_pool_publish_route import (
        FakeRuntimeManager,
        PublishOwnerTransport,
        _record_and_store,
        _schedule_receipt,
    )
    from services.foundation.reliable_delivery import AtomicJsonRecordStore
    from services.persona.persona_cycle_controller import CycleOwners, PersonaCycleController
    from services.persona.pool_autonomy_cycle import (
        HttpPoolCyclePorts,
        PoolAutonomyCycle,
        governed_dataset_loader,
    )
    from services.research.alpha_replication.shared_stores import SharedReplicationGate
    from services.research.tests.test_candidate_registration import (
        AUDIENCE,
        ISSUER,
        SECRET,
        OwnerEnvironment,
        _governed_passing_evaluation_for_artifact,
        _template_entries,
    )
    from services.research.tests.test_research_single_owner_routes import _InMemoryStore
    from services.research.write_owner import ResearchWriteOwner
    from services.runtime_auth_inbound import encode_jwt_hs256

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "services" / "control-plane" / "persona"))
    from services.control_plane.persona.persona_strategy_pool import (
        AppendPoolVersionRequest,
        PersonaStrategyPoolStore,
    )

    research_env = OwnerEnvironment(tmp_path, monkeypatch)
    for token_var in (
        "RESEARCH_PERSONA_SERVICE_TOKEN",
        "RESEARCH_REGISTRY_SERVICE_TOKEN",
        "RESEARCH_GOVERNANCE_PROPOSER_TOKEN",
        "RESEARCH_GOVERNANCE_REVIEWER_TOKEN",
        "RESEARCH_GOVERNANCE_APPROVER_TOKEN",
    ):
        monkeypatch.setenv(token_var, "configured-test-token")

    research_tok = encode_jwt_hs256(
        {
            "sub": "persona-pool-cycle",
            "roles": ["viewer"],
            "tenant_id": _E2E_TENANT,
            "iss": ISSUER,
            "aud": AUDIENCE,
            "exp": int(time.time()) + 900,
        },
        secret=SECRET,
    )
    research_headers = {"Authorization": "Bearer " + research_tok, "X-Tenant-Id": _E2E_TENANT}
    dataset = _recorded_twse_dataset_stdlib(symbols)
    tpl_views = _template_entries(template_id) if register_templates else []

    def retrain_owner_call(**kw):
        if kw.get("service") == "persona":
            return {
                "tenant_id": _E2E_TENANT,
                "persona_id": persona_id,
                "marketScope": {},
                "traits": {"instruments": [f"{sym}.TWSE" for sym in symbols]},
            }
        if kw.get("service") == "registry" and "/api/registry/alpha-templates" in str(kw.get("url", "")):
            return tpl_views
        return research_env.owner_call(**kw)

    monkeypatch.setattr(research_env.research, "_retrain_call", retrain_owner_call)
    monkeypatch.setattr(research_env.research, "_RETRAIN_DATASET_LOADER", lambda *a, **k: dataset)

    # Fixture-only evaluation binding on the recorded TWSE dataset (explicitly isolated).
    orig_eval_cand = SharedReplicationGate.evaluate_candidate

    def evaluate_with_recorded_backtest(self, request):
        artifact = request.research_handoff["strategy_artifact"]
        passing_eval = _governed_passing_evaluation_for_artifact(
            artifact, dataset, run_id="bt-" + artifact["artifact_id"][-12:]
        )
        self.backtest_run_store.record(passing_eval)
        request.backtest_evaluation = copy.deepcopy(passing_eval)
        return orig_eval_cand(self, request)

    monkeypatch.setattr(SharedReplicationGate, "evaluate_candidate", evaluate_with_recorded_backtest)

    def registry_reader(rid: str, tenant: str):
        resp = research_env.registry_client.get(
            f"/api/registry/entries/{rid}", headers=research_env.registry_headers(tenant)
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["entry"]

    pool = PersonaStrategyPoolStore(
        AtomicJsonRecordStore(tmp_path / "pools.json"),
        registry_reader=registry_reader,
        owner_lister=lambda pid, tenant: [],
        market_boundary_provider=lambda: SimpleNamespace(
            snapshot_id="gmd-2026-11-24-0123456789abcdef",
            as_of="2026-11-25T00:00:00+00:00",
            symbols=("2330.TW", "2317.TW", "0050.TW", "2412.TW", "2883.TW"),
        ),
    )
    pool.append(
        persona_id,
        _E2E_TENANT,
        AppendPoolVersionRequest(
            expected_version=0,
            change_reason="empty_pool_fixture",
            members=[],
        ),
        actor_id="fixture",
    )

    runtime = None
    pub_transport = None
    publisher = None
    if with_publisher:
        runtime = FakeRuntimeManager()
        pub_transport = PublishOwnerTransport(runtime)
        prov_store, prov_record = _record_and_store()
        coordinator = PersonaProvisioningCoordinator(
            store=prov_store,
            transport=pub_transport,
            schedule_registrar=lambda p, pl, b: _schedule_receipt(p, pl, b),
            lease_owner="test-worker",
            actor_id="pantheon-persona-provisioner",
            runtime_binding_reader=runtime.reader,
        )
        coordinator.coordinate(prov_record)
        publisher = PersonaPoolPublisher(
            coordinator=coordinator,
            pool_store=pool,
            records=InMemoryPublishRecords(),
        )
        # Seed the emptied pool v1 as already published so Days 1-2 report unchanged
        # and only the admitted member triggers a new envelope_publication consultation.
        publisher.publish(
            tenant_id=_E2E_TENANT,
            persona_id=persona_id,
            requested_by="bootstrap",
            pool_version=1,
            stage="paper",
            defer_confirmation=False,
        )

    tickets = ResearchWriteOwner(
        tickets_store=_InMemoryStore(), experiments_store=_InMemoryStore(), notes_store=_InMemoryStore()
    )
    monkeypatch.setattr(research_env.research, "_write_owner", tickets)
    memory, http_calls = [], []

    def mirror_registry_to_publisher(entry: dict):
        if pub_transport is not None:
            rid = entry["registry_id"]
            pub_transport.objects[("registry", f"/api/registry/strategy-artifacts/{rid}")] = {
                "entry": copy.deepcopy(entry),
                "deployment_stage": "none",
            }

    def transport(method, service, path, tenant, body=None):
        http_calls.append((method, service, path))
        assert tenant == _E2E_TENANT
        if service == "research":
            resp = research_env.research_client.request(method, path, json=body, headers=research_headers)
            if path.startswith("/api/research/tickets/") and resp.status_code == 404:
                raise urllib.error.HTTPError(path, 404, "ticket not found", {}, None)
            assert resp.status_code in (200, 201), resp.text
            if path.endswith("/persona-demands/reconcile"):
                for t in list(threading.enumerate()):
                    if t.name.startswith("retrain-executor-"):
                        t.join(900)
                        assert not t.is_alive()
            return resp.json()
        if service == "registry":
            resp = research_env.registry_client.request(
                method, path, json=body, headers=research_env.registry_headers(tenant)
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            if isinstance(data, dict) and isinstance(data.get("entry"), dict):
                mirror_registry_to_publisher(data["entry"])
            elif isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and isinstance(item.get("entry"), dict):
                        mirror_registry_to_publisher(item["entry"])
            return data
        if service == "bff" and path == f"/bff/personas/{persona_id}/strategy-pool/publish-history":
            if publisher is None:
                return {"data": {"published": {}}}
            return {"data": publisher.history(tenant, persona_id)}
        if service == "bff" and path == f"/bff/personas/{persona_id}/strategy-pool/publish":
            assert publisher is not None
            return {
                "data": publisher.publish(
                    tenant_id=tenant,
                    persona_id=persona_id,
                    requested_by=f"persona:{persona_id}",
                    pool_version=body["pool_version"],
                    stage=body["stage"],
                    defer_confirmation=body.get("defer_confirmation", True),
                )
            }
        if service == "evolution" and method == "GET" and path.startswith("/api/evolution/proposals"):
            return []
        if service == "memory" and method == "POST":
            memory.append(body)
            return {"created": True}
        if service == "memory":
            return {"entries": [{"content": {"tags": m["tags"]}} for m in memory]}
        raise AssertionError((method, service, path))

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "services" / "training-session"))
    authority = importlib.import_module("evaluation_authority")
    monkeypatch.setattr(authority, "load_evaluation_authority", lambda *a, **k: SimpleNamespace(vectorbt_dataset=dataset))
    gov_env = {
        "PERSONA_POOL_CANONICAL_DATASET_PATH": "/governed/dataset.json",
        "PERSONA_POOL_THRESHOLD_POLICY_PATH": "/governed/policy.json",
    }
    consult = _RefillConsultationOwner()
    import services.consultation.client as consultation_client

    monkeypatch.setattr(consultation_client, "ConsultationServiceClient", consult.factory)
    ports = HttpPoolCyclePorts(
        transport,
        pool_store=pool,
        dataset_loader=governed_dataset_loader(gov_env),
        env=gov_env,
    )
    day_calls = {"count": 0}

    def _discover_for_demand(persona, demand):
        if day_calls["count"] == 1 and not register_templates:
            return {"matches": [], "excluded": [], "candidates_considered": 0}
        return {
            "matches": [{
                "match_id": match_id,
                "matched_object_id": "seed-1",
                "matched_object_type": "seed",
                "score": 49,
                "recommended_action": {"type": "create_research_ticket", "reason": "research"},
            }],
            "excluded": [],
            "candidates_considered": 1,
        }

    monkeypatch.setattr(ports, "discover_for_demand", _discover_for_demand)

    obs_dates = sorted({r["date"] for r in dataset["records"]})[-20:]
    observations = [
        {
            "date": d,
            "source_ref": "test:risk-owner",
            "gross_notional": 20,
            "gross_limit": 100,
            "drawdown": 0.01,
            "drawdown_limit": 0.1,
        }
        for d in obs_dates
    ]

    class _EmptyPoolOwners(CycleOwners):
        def observe(self, persona, *, since=None):
            current = self.pool_store.current(persona_id, _E2E_TENANT)
            return {
                "pool": current,
                "pool_health": self.pool_store.health(persona_id, _E2E_TENANT, {}, observations),
                "books": {},
                "observations": observations,
                "unavailable": [],
                "telemetry_refs": [],
                "incident_refs": [],
                "human_feedback_refs": [],
                "harness_version": 1,
            }

    controller = PersonaCycleController(
        None,
        _EmptyPoolOwners(None, pool),
        store_path=tmp_path / "packets.jsonl",
        turn_runner=lambda *a: SimpleNamespace(status="error", persona_id=persona_id, decision="", to_dict=lambda: {}),
        pool_cycle=PoolAutonomyCycle(ports),
    )
    persona = {
        "persona_id": persona_id,
        "tenant_id": _E2E_TENANT,
        "lifecycle_state": "paper_owner",
        "name": "Isolated Refill Persona",
        "mandate": "Taiwan momentum",
        "required_data_sources": ["tw-margin-balance"],
    }

    def run_day(iso_day: str, run_num: int):
        day_calls["count"] = run_num
        ts_ms = int(datetime.fromisoformat(iso_day + "T10:00:00+00:00").timestamp() * 1000)
        return controller.consume_run(
            persona,
            "job-1",
            {"runId": f"run-{run_num}", "runAtMs": ts_ms, "jobId": "job-1", "status": "ok"},
        )

    return SimpleNamespace(
        research_env=research_env,
        pool=pool,
        tickets=tickets,
        consult=consult,
        publisher=publisher,
        runtime=runtime,
        http_calls=http_calls,
        run_day=run_day,
        mirror_registry_to_publisher=mirror_registry_to_publisher,
    )


def test_e2e_qualified_isolated_refill_chain_and_idempotent_retry(tmp_path, monkeypatch):
    """Qualified 3-symbol recorded TWSE candidate walks the full 9-stage refill chain and converges idempotently."""
    world = _build_refill_world(
        tmp_path, monkeypatch, symbols=("2330", "2883", "0050"),
        template_id="qlib_alpha158:KMID", with_publisher=True,
    )
    packets = []

    # Day 1 (Mon 2026-12-14): emptied pool opens exactly 1 demand and 1 ticket.
    p1 = world.run_day("2026-12-14", 1)
    packets.append(p1)
    c1 = p1["pool_autonomy"]
    assert c1["status"] == "completed", c1.get("reason")
    assert c1["decide"]["kind"] == "open_demand", c1
    demands = world.research_env.research.research_demand_store.list(_E2E_TENANT, _E2E_PERSONA, "open")
    assert len(demands) == 1
    demand_id = demands[0]["demand_id"]
    assert world.http_calls.count(("POST", "research", "/api/research/tickets")) == 1

    # Day 2 (Tue 2026-12-15): real template search registered + approved + baseline -> trace visible -> trial consult opened.
    p2 = world.run_day("2026-12-15", 2)
    packets.append(p2)
    c2 = p2["pool_autonomy"]
    demand_row = world.research_env.research.research_demand_store.list(_E2E_TENANT, _E2E_PERSONA)[0]
    attempts = demand_row["discovery"]["template_search"]["attempts"]
    assert len(attempts) == 1
    artifact_id, attempt = next(iter(attempts.items()))
    assert attempt["status"] == "admitted"
    assert attempt["registration"]["status"] == "approved"
    approval_id = attempt["registration"]["approval_decision_id"]
    assert attempt["registration"]["baseline_ref"] == approval_id
    trace_row, = c2["orient"]["registration_trace"]["demands"][demand_id]
    assert trace_row["attempt_id"] == trace_row["registry_id"] == trace_row["candidate_ref"] == artifact_id
    assert trace_row["approval_decision_id"] == trace_row["baseline_ref"] == approval_id
    assert c2["orient"]["candidate_count"] == 1
    assert c2["decide"]["kind"] == "admit_trial"
    assert c2["act"]["receipts"][0]["status"] == "consultation_opened"
    assert world.http_calls.count(("POST", "research", "/api/research/tickets")) == 1
    assert len(world.research_env.research.research_demand_store.list(_E2E_TENANT, _E2E_PERSONA)) == 1

    # Mid-chain probe check (paginated across 2 pages): pending at consultation.
    padded_mid = list(packets) + [{"packet_id": f"filler-{i}"} for i in range(25)]
    mid_report = _paginated_probe_check(
        padded_mid, {_E2E_PERSONA: world.publisher.history(_E2E_TENANT, _E2E_PERSONA)},
        list(world.runtime.bindings.values()), datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
    )
    assert mid_report["verdict"] == "pending" and mid_report["failed_personas"] == []
    for st in ("demand_open", "search_attempted", "registered", "candidate_visible"):
        assert stage(mid_report, _E2E_PERSONA, st)["status"] == "passed"
    assert stage(mid_report, _E2E_PERSONA, "consultation")["status"] == "pending"

    # Day 3 (Wed 2026-12-16): approving trial consultation -> admits member via unmodified pool policy, opens publish consult.
    world.consult.publish_all_pending("trial_admission", "approve")
    p3 = world.run_day("2026-12-16", 3)
    packets.append(p3)
    c3 = p3["pool_autonomy"]
    admit_receipt = next(r for r in c3["act"]["receipts"] if r.get("route") == probe.ADMIT_ROUTE)
    assert admit_receipt["status"] == "applied", admit_receipt
    members = world.pool.current(_E2E_PERSONA, _E2E_TENANT)["members"]
    assert len(members) == 1 and members[0]["artifact_ref"] == artifact_id and members[0]["stage"] == "trial"
    assert c3["act"]["publication"]["status"] == "consultation_opened"

    # Day 4 (Thu 2026-12-17): approving envelope publication consultation -> publishes envelope & moves runtime binding.
    world.consult.publish_all_pending("envelope_publication", "approve")
    p4 = world.run_day("2026-12-17", 4)
    c4 = p4["pool_autonomy"]
    pub = c4["act"]["publication"]
    # PoolPublishPort defaults to defer_confirmation=True; if dispatched asynchronously,
    # the next cycle confirms the exact dispatch without opening a second consultation.
    confirm_packets = [p4]
    if pub["status"] == "unconfirmed":
        pre_hist = world.publisher.history(_E2E_TENANT, _E2E_PERSONA)
        pre_latest = max(pre_hist["published"].values(), key=lambda e: int(e["pool_version"]))
        assert pre_latest["status"] == "dispatched", pre_latest
        p4b = world.run_day("2026-12-18", 5)
        confirm_packets.append(p4b)
        pub = p4b["pool_autonomy"]["act"]["publication"]
        assert pub["status"] in ("published", "unchanged"), pub
        confirmed_day, next_day, next_num = "2026-12-18", "2026-12-21", 6
    else:
        assert pub["status"] == "published", pub
        confirmed_day, next_day, next_num = "2026-12-17", "2026-12-18", 5
    confirmed_at = datetime.fromisoformat(confirmed_day + "T12:00:00+00:00")
    history = world.publisher.history(_E2E_TENANT, _E2E_PERSONA)
    latest_pub = max(history["published"].values(), key=lambda e: int(e["pool_version"]))
    assert latest_pub["status"] == "published", latest_pub
    env_id = latest_pub["envelope_artifact_id"]
    bindings_rows = list(world.runtime.bindings.values())
    active = [b for b in bindings_rows if b["artifact_id"] == env_id and b["status"] == "active"]
    assert len(active) == 1

    # Replay scope for the original no_live_members refill episode (9-stage pass):
    # Days 1-3 OODA packets (the active window of demand_id before Day 4 marks it satisfied
    # and opens the follow-up gross_utilisation demand), paired with the confirmed publish-history
    # and active runtime-bindings observed at confirmed_at (Day 5 when deferred confirmation ran).
    no_live_members_packets = list(packets)
    padded_full = no_live_members_packets + [{"packet_id": f"filler-{i}"} for i in range(25)]
    full_report = _paginated_probe_check(
        padded_full, {_E2E_PERSONA: history}, bindings_rows, confirmed_at,
    )
    assert full_report["verdict"] == "passed", full_report
    assert full_report["failed_personas"] == []
    assert [s["status"] for s in full_report["personas"][0]["stages"]] == ["passed"] * 9
    assert stage(full_report, _E2E_PERSONA, "demand_open")["values"]["demand_id"] == demand_id
    assert stage(full_report, _E2E_PERSONA, "admitted")["values"]["candidate_ref"] == artifact_id
    assert stage(full_report, _E2E_PERSONA, "published")["values"]["envelope_artifact_id"] == env_id
    assert stage(full_report, _E2E_PERSONA, "running")["values"]["envelope_artifact_id"] == env_id
    assert stage(full_report, _E2E_PERSONA, "running")["values"]["member"] == artifact_id

    # Retry idempotency -> no_live_members demand is satisfied (never reopened);
    # the follow-up gross_utilisation demand (fixture gross_utilisation=0.2 < low_utilisation=0.6)
    # is opened once, and repeating the next cycle creates zero duplicate demands, tickets, or publications.
    demands_before_retry = world.research_env.research.research_demand_store.list(_E2E_TENANT, _E2E_PERSONA)
    tickets_before_retry = world.http_calls.count(("POST", "research", "/api/research/tickets"))
    by_id = {d["demand_id"]: d for d in demands_before_retry}
    assert by_id[demand_id]["status"] == "satisfied"
    assert sum(d["short_measure"] == "no_live_members" for d in demands_before_retry) == 1
    gross_demands = [d for d in demands_before_retry if d["short_measure"] == "gross_utilisation"]
    assert len(gross_demands) == 1, demands_before_retry
    gross_demand_id = gross_demands[0]["demand_id"]
    assert gross_demand_id != demand_id
    assert gross_demands[0]["status"] == "open"
    p_next = world.run_day(next_day, next_num)
    assert p_next["pool_autonomy"]["act"]["publication"]["status"] == "unchanged"
    assert world.http_calls.count(("POST", "research", "/api/research/tickets")) == tickets_before_retry
    assert len(world.research_env.research.research_demand_store.list(_E2E_TENANT, _E2E_PERSONA)) == len(demands_before_retry)

    # Full packet stream (Days 1-6, including confirm_packets and retry p_next):
    # follow-up gross_utilisation demand is open and pending at registered=registration_failed
    # within budget, while the original admitted member stays admitted/published/running passed.
    post_report = _paginated_probe_check(
        packets + confirm_packets + [p_next],
        {_E2E_PERSONA: world.publisher.history(_E2E_TENANT, _E2E_PERSONA)},
        list(world.runtime.bindings.values()),
        datetime.fromisoformat(next_day + "T12:00:00+00:00"),
    )
    assert post_report["verdict"] == "pending" and post_report["failed_personas"] == [], post_report
    assert post_report["personas"][0]["short_measures"] == ["gross_utilisation"]
    assert stage(post_report, _E2E_PERSONA, "demand_open")["status"] == "passed"
    assert stage(post_report, _E2E_PERSONA, "demand_open")["values"]["demand_id"] == gross_demand_id
    assert stage(post_report, _E2E_PERSONA, "search_attempted")["status"] == "passed"
    assert stage(post_report, _E2E_PERSONA, "registered")["status"] == "pending"
    assert stage(post_report, _E2E_PERSONA, "registered")["reason"] == "registration_failed"
    assert stage(post_report, _E2E_PERSONA, "registered")["values"]["demand_id"] == gross_demand_id
    assert stage(post_report, _E2E_PERSONA, "candidate_visible")["status"] == "pending"
    assert stage(post_report, _E2E_PERSONA, "candidate_visible")["reason"] == "candidate_count_0"
    assert stage(post_report, _E2E_PERSONA, "admitted")["status"] == "passed"
    assert stage(post_report, _E2E_PERSONA, "admitted")["values"]["candidate_ref"] == artifact_id
    assert stage(post_report, _E2E_PERSONA, "published")["status"] == "passed"
    assert stage(post_report, _E2E_PERSONA, "published")["values"]["envelope_artifact_id"] == env_id
    assert stage(post_report, _E2E_PERSONA, "running")["status"] == "passed"
    assert stage(post_report, _E2E_PERSONA, "running")["values"]["envelope_artifact_id"] == env_id
    assert stage(post_report, _E2E_PERSONA, "running")["values"]["member"] == artifact_id


def test_e2e_persona_6507_search_only_stall_and_retry_idempotency(tmp_path, monkeypatch):
    """Reproduce persona-6507 stalled:search_only with ticket closure and zero duplicate demands/tickets."""
    pid = "persona-6507750312870d03a241"
    world = _build_refill_world(
        tmp_path, monkeypatch, persona_id=pid, register_templates=False,
        match_id="psm-843f4e2a1fea8d3c", with_publisher=False,
    )
    # Day 1 opens the demand; demand_open begins on Day 2 (2026-12-15).
    # Days 2..5 (12-15 -> 12-18) = 3 weekday cycles (pending); Day 6 (12-21) = 4 (>3, stalled).
    days = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21"]
    packets = []
    ticket_id = None
    for idx, day in enumerate(days, start=1):
        pk = world.run_day(day, idx)
        packets.append(pk)
        if idx == 2:
            demand = world.research_env.research.research_demand_store.list(_E2E_TENANT, pid)[0]
            ticket_id = demand["discovery"]["actions"][0]["ticket_id"]
            world.tickets.patch_research_ticket(ticket_id, patch={"status": "closed"}, actor_id="fixture")

    assert world.http_calls.count(("POST", "research", "/api/research/tickets")) == 1
    demands = world.research_env.research.research_demand_store.list(_E2E_TENANT, pid)
    assert len(demands) == 1
    demand_id = demands[0]["demand_id"]
    assert world.tickets.get_research_ticket(ticket_id)["status"] == "closed"

    # Days 1..5 (2026-12-15 -> 2026-12-18, span=3 <= 3): pending inside budget.
    pending_report = _paginated_probe_check(packets[:5], {}, [], datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc))
    assert pending_report["verdict"] == "pending"
    assert stage(pending_report, pid, "registered")["reason"] == "search_only"
    assert stage(pending_report, pid, "candidate_visible")["reason"] == "candidate_count_0"

    # Days 1..6 (2026-12-15 -> 2026-12-21, span=4 > 3): stalled:search_only with demand, action and match in tail.
    stalled_report = _paginated_probe_check(packets, {}, [], datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc))
    assert stalled_report["verdict"] == "failed" and stalled_report["failed_personas"] == [pid]
    assert stage(stalled_report, pid, "registered")["reason"] == "stalled:search_only"
    assert stage(stalled_report, pid, "candidate_visible")["reason"] == "stalled:no_candidate"
    for not_reached in ("admitted", "published", "running"):
        assert stage(stalled_report, pid, not_reached)["reason"] == "not_reached"
    tail = probe.render(stalled_report)[-2000:]
    assert f"STALLED {pid} at registered reason=stalled:search_only" in tail
    assert f"demand={demand_id} action=create_research_ticket match=psm-843f4e2a1fea8d3c" in tail
    assert f"VERDICT failed failed={pid}" in tail


def test_e2e_unqualified_candidates_stop_at_registered_admitted_or_running(tmp_path, monkeypatch):
    """Unqualified cases stop at their exact failing stage without loosening gates or duplicating work."""
    # 1. Stopped at admitted: 2-symbol recorded TWSE dataset fails unmodified pool policy.
    world = _build_refill_world(tmp_path, monkeypatch, symbols=("2330", "2883"), with_publisher=False)
    p1 = world.run_day("2026-12-14", 1)
    p2 = world.run_day("2026-12-15", 2)
    world.consult.publish_all_pending("trial_admission", "approve")
    p3 = world.run_day("2026-12-16", 3)
    p4 = world.run_day("2026-12-17", 4)
    admit_receipt = next(r for r in p3["pool_autonomy"]["act"]["receipts"] if r.get("route") == probe.ADMIT_ROUTE)
    assert admit_receipt["status"] == "refused"
    assert world.pool.current(_E2E_PERSONA, _E2E_TENANT)["members"] == []
    assert world.http_calls.count(("POST", "research", "/api/research/tickets")) == 1
    assert len(world.research_env.research.research_demand_store.list(_E2E_TENANT, _E2E_PERSONA)) == 1
    admit_report = _paginated_probe_check(
        [p1, p2, p3], {}, [], datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    )
    assert stage(admit_report, _E2E_PERSONA, "registered")["status"] == "passed"
    assert stage(admit_report, _E2E_PERSONA, "candidate_visible")["status"] == "passed"
    assert stage(admit_report, _E2E_PERSONA, "admitted")["status"] == "pending"
    assert stage(admit_report, _E2E_PERSONA, "admitted")["reason"].startswith("admission_refused:")
    assert stage(admit_report, _E2E_PERSONA, "published")["reason"] == "not_reached"
    assert stage(admit_report, _E2E_PERSONA, "running")["reason"] == "not_reached"

    # 2. Stopped at registered (registration_refused) never advances to candidate_visible or admitted.
    refused_packets = []
    for day in ("2026-12-02", "2026-12-08"):
        pk = packet("p-reg", day)
        pk["pool_autonomy"]["orient"]["registration_trace"] = {
            "tenant_id": "t1",
            "demands": {"rd-1": [{"attempt_id": "art-1", "status": "registration_refused"}]},
        }
        refused_packets.append(pk)
    reg_report = run(refused_packets)
    assert stage(reg_report, "p-reg", "registered")["reason"] == "stalled:registration_refused"
    assert stage(reg_report, "p-reg", "candidate_visible")["status"] != "passed"
    assert stage(reg_report, "p-reg", "admitted")["reason"] == "not_reached"

    # 3. Stopped at running: paused binding stays pending, missing binding fails.
    cycles, history = candidate_cycles()
    paused = {"runtime_id": "rt-1", "status": "paused", "artifact_id": "env-1", "artifact_version": "v7"}
    assert stage(run(cycles, history, bindings_body([paused])), "p1", "running")["reason"] == "binding_present_status_paused"
    missing_report = run(cycles, history, bindings_body([]))
    assert stage(missing_report, "p1", "running")["reason"] == "stalled:published_envelope_has_no_runtime_binding"
