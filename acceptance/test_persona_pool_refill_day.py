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


def _paginated_probe_check(packets_list, history_by_persona, bindings_rows, now, *, demands_by_persona=None):
    """Run probe.check through the real ControlLoopsService page_size=20 pagination."""
    from urllib.parse import unquote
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
            pid = unquote(path.split("/")[3])
            return {"data": history_by_persona.get(pid, {"published": {}})}
        if path.startswith("/bff/personas/") and demands_by_persona is not None:
            pid = unquote(path.split("/")[3])
            snap = now.isoformat().replace("+00:00", "Z")
            return {
                "data": {"id": pid, "tenantId": _E2E_TENANT,
                         "strategyPool": {"openDemands": demands_by_persona.get(pid, [])}},
                "meta": {"snapshot_at": snap, "surfaces": {
                    "open_demands": {"status": "ok", "source": "research_owner",
                                     "reason": None, "snapshot_at": snap}}},
            }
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

    # Days 1..5 (2026-12-15 -> 2026-12-18, span=3 <= 3): pending inside budget for ticket-only demand.
    import copy
    open_demands = {pid: world.research_env.research.research_demand_store.list(_E2E_TENANT, pid, "open")}
    ticket_only_demands = copy.deepcopy(open_demands)
    for row in ticket_only_demands[pid]:
        if isinstance(row.get("discovery"), dict):
            row["discovery"].pop("template_search", None)
    pending_report = _paginated_probe_check(
        packets[:5], {}, [], datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc),
        demands_by_persona=ticket_only_demands,
    )
    assert pending_report["verdict"] == "pending"
    assert stage(pending_report, pid, "registered")["reason"] == "search_only"
    assert stage(pending_report, pid, "candidate_visible")["reason"] == "candidate_count_0"

    # Days 1..6 (2026-12-15 -> 2026-12-21, span=4 > 3): stalled:search_only with demand, action and match in tail.
    stalled_report = _paginated_probe_check(
        packets, {}, [], datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc),
        demands_by_persona=ticket_only_demands,
    )
    assert stalled_report["verdict"] == "failed" and stalled_report["failed_personas"] == [pid]
    assert stage(stalled_report, pid, "registered")["reason"] == "stalled:search_only"
    assert stage(stalled_report, pid, "candidate_visible")["reason"] == "stalled:no_candidate"
    for not_reached in ("admitted", "published", "running"):
        assert stage(stalled_report, pid, not_reached)["reason"] == "not_reached"
    tail = probe.render(stalled_report)[-2000:]
    assert f"STALLED {pid} at registered reason=stalled:search_only" in tail
    assert f"demand={demand_id} action=create_research_ticket match=psm-843f4e2a1fea8d3c" in tail
    assert f"VERDICT failed failed={pid}" in tail

    # Real owner record with empty search_completed (0 attempts, 0 excluded) fails immediately as exhausted.
    exhausted_report = _paginated_probe_check(
        packets[:5], {}, [], datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc),
        demands_by_persona=open_demands,
    )
    assert exhausted_report["verdict"] == "failed" and exhausted_report["failed_personas"] == [pid]
    assert stage(exhausted_report, pid, "registered")["reason"] == "stalled:template_search_exhausted"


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


# ---------------------------------------------------------------------------
# Owner evaluation progress diagnosis tests (POOL-REFILL-OWNER-PROGRESS-20261227).
# ---------------------------------------------------------------------------

HOSTED_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _traced_packet(pid, day, *, demands=("rd-1",), tenant="t1", count=0, publication=None):
    pk = packet(pid, day, demands=demands, count=count,
                discovery=[{"demand_id": d, "matched": 0, "reason": None, "actions": []} for d in demands],
                publication=publication)
    pk["tenant_id"] = tenant
    pk["pool_autonomy"]["orient"]["registration_trace"] = {
        "tenant_id": tenant, "demands": {d: [] for d in demands},
    }
    return pk


_UNSET = object()


def _fresh_attempt(aid, tid, did, pid="p1", *, day="2026-12-25", gate_ts=None, tenant="t1",
                   family="template:qlib_alpha158:beta", dataset="gmd-2026-12-24-abc",
                   gate_run_id=None, status="rejected", failed_checks=_UNSET,
                   paper_only=True, include_attempt_day=True, backtest_run_id=None, checks=None,
                   registration=None, registration_error=None, criterion_id="real_backtest_validation",
                   rbv_status=None, rbv_reason=None, gate_metadata=None, rbv_family_id=None,
                   replication_status=None, artifact_ref=None):
    ts = gate_ts or f"{day}T10:15:00Z"
    is_admitted = status == "admitted"
    eff_rbv_status = ("passed" if is_admitted else "failed") if rbv_status is None else rbv_status
    eff_checks = (
        {"oos_sharpe_positive_after_costs": is_admitted}
        if checks is None else checks
    )
    eff_failed_checks = (
        ([] if is_admitted else ("oos_sharpe_positive_after_costs",))
        if failed_checks is _UNSET else failed_checks
    )
    details = {"status": eff_rbv_status}
    if backtest_run_id is not False:
        details["backtest_run_id"] = backtest_run_id or f"bt-{aid}"
    if artifact_ref is not None:
        details["artifact_ref"] = artifact_ref
    if eff_checks is not False:
        details["checks"] = eff_checks
    if eff_failed_checks is not None:
        details["failed_checks"] = list(eff_failed_checks)
    if rbv_reason is not None:
        details["reason"] = rbv_reason
    if rbv_family_id is not None:
        details["family_id"] = rbv_family_id
    gate_obj = {
        "gate_run_id": f"gate-{aid}" if gate_run_id is None else gate_run_id,
        "candidate_id": aid,
        "admission_status": status,
        "timestamp": ts,
        "summary": "Real Taiwan backtest passed" if is_admitted else "Real backtest failed admission conditions",
        "results": [{"criterion_id": criterion_id, "passed": is_admitted, "details": details}],
    }
    if replication_status is not False:
        default_rep = "passed" if status == "admitted" else ("failed" if status == "rejected" else status)
        gate_obj["replication_status"] = default_rep if replication_status is None else replication_status
    if gate_metadata is not None:
        gate_obj["metadata"] = gate_metadata
    row = {
        "template_id": tid, "family_id": family, "dataset_id": dataset,
        "demand_ref": did, "persona_id": pid, "tenant_id": tenant, "paper_only": paper_only,
        "status": status,
        "gate": gate_obj,
    }
    if include_attempt_day:
        row["attempt_day"] = day
    if registration is not None:
        row["registration"] = registration
    if registration_error is not None:
        row["registration_error"] = registration_error
    return row


def _reused_attempt(aid, tid, did, pid="p1", *, day="2026-12-25", tenant="t1", source_did="rd-src"):
    return {
        "template_id": tid, "family_id": "template:qlib_alpha158:beta",
        "dataset_id": "gmd-2026-12-24-abc", "demand_ref": did,
        "attempt_day": day, "persona_id": pid, "tenant_id": tenant,
        "reused_from": {"demand_id": source_did, "attempt_id": "src-" + aid, "gate_run_id": "gate-src-" + aid},
        "status": "rejected", "summary": "Real backtest failed admission conditions",
    }


def _demand_record(did, pid="p1", *, tenant="t1", created_at="2026-12-08T10:00:00Z",
                   expires_at="2027-01-07T10:00:00Z", status="open",
                   search_reason=None, attempts=None, excluded_by_reason=None, has_search=True):
    row = {
        "schema_version": "research_demand.v1", "demand_id": did, "tenant_id": tenant,
        "persona_id": pid, "short_measure": "no_live_members", "status": status,
        "created_at": created_at, "expires_at": expires_at,
    }
    if has_search:
        row["discovery"] = {"template_search": {
            "run_at": "2026-12-25T10:20:00Z",
            "reason": search_reason,
            "attempts": attempts if attempts is not None else {},
            "excluded_by_reason": excluded_by_reason or {},
        }}
    return row


def _detail_body(pid, demands, *, tenant="t1", snapshot_at=None, surface=None, data_overrides=None):
    snap = snapshot_at or HOSTED_NOW.isoformat().replace("+00:00", "Z")
    surf = surface if surface is not None else {
        "status": "ok", "source": "research_owner", "reason": None, "snapshot_at": snap,
    }
    data = {"id": pid, "tenantId": tenant, "strategyPool": {"openDemands": demands}}
    if data_overrides:
        data.update(data_overrides)
    return {"data": data, "meta": {"snapshot_at": snap, "surfaces": {"open_demands": surf}}}


def _run_with_details(packets, details, *, now=HOSTED_NOW, bindings=None, history=None):
    def detail_fn(pid):
        val = details[pid]
        if isinstance(val, Exception):
            raise val
        return val
    return probe.judge(
        body(packets),
        lambda pid: history if history is not None else {"data": {"published": {}}},
        bindings if bindings is not None else bindings_body([]),
        now,
        lambda did: {"decision_id": did, "status": "queued"},
        fetch_detail=detail_fn,
    )


def test_hosted_dev_f393f43e81_multi_persona_mixed_legacy_and_new_diagnosis():
    # Models State Probes 51986167710 on f393f43e81 (2026-12-25 cycle):
    # - p-a / rd-c5d1213ec240f1a19c65: 1 fresh rejected (memory guard) + 0 reused + old legacy row without attempt_day
    # - p-b / rd-4ce801eb63a859cb49ec: 8 fresh rejected (time budget) + 1 reused + old legacy row without attempt_day
    # - p-c / rd-274954370399a74a80d6: 5 fresh rejected (time budget) + 9 reused (fresh started 2026-12-25, inside budget)
    #   plus secondary demand rd-49da96dd116b34d280f6: 0 attempts + registry timeout (created 2026-12-24, inside budget)
    d_a, d_b, d_c, d_c2 = (
        "rd-c5d1213ec240f1a19c65", "rd-4ce801eb63a859cb49ec",
        "rd-274954370399a74a80d6", "rd-49da96dd116b34d280f6",
    )
    packets = [
        _traced_packet("p-a", d, demands=(d_a,)) for d in ("2026-12-18", "2026-12-24", "2026-12-25")
    ] + [
        _traced_packet("p-b", d, demands=(d_b,)) for d in ("2026-12-18", "2026-12-24", "2026-12-25")
    ] + [
        _traced_packet("p-c", d, demands=(d_c, d_c2) if d == "2026-12-25" else (d_c,))
        for d in ("2026-12-18", "2026-12-24", "2026-12-25")
    ]
    att_a = {
        "a-leg": _fresh_attempt("a-leg", "alpha101:#12", d_a, "p-a", day="2026-12-18", include_attempt_day=False),
        "a-new": _fresh_attempt("a-new", "qlib_alpha158:BETA10", d_a, "p-a", day="2026-12-25"),
    }
    att_b = {
        "b-leg": _fresh_attempt("b-leg", "alpha101:#1", d_b, "p-b", day="2026-12-18", include_attempt_day=False),
        "b-r0": _reused_attempt("b-r0", "qlib_alpha158:BETA10", d_b, "p-b", day="2026-12-25", source_did=d_a),
        **{f"b-n{i}": _fresh_attempt(f"b-n{i}", f"qlib_alpha158:B{i}", d_b, "p-b", day="2026-12-25") for i in range(8)},
    }
    att_c = {
        **{f"c-n{i}": _fresh_attempt(f"c-n{i}", f"qlib_alpha158:C{i}", d_c, "p-c", day="2026-12-25") for i in range(5)},
        **{f"c-r{i}": _reused_attempt(f"c-r{i}", f"qlib_alpha158:R{i}", d_c, "p-c", day="2026-12-25", source_did=d_b)
           for i in range(9)},
    }
    details = {
        "p-a": _detail_body("p-a", [_demand_record(
            d_a, "p-a", search_reason="template_search_unavailable:market_evaluation_over_memory:1010708480+469762048:1610612736",
            attempts=att_a)]),
        "p-b": _detail_body("p-b", [_demand_record(
            d_b, "p-b", search_reason="run_time_budget_exhausted", attempts=att_b)]),
        "p-c": _detail_body("p-c", [
            _demand_record(d_c, "p-c", search_reason="run_time_budget_exhausted", attempts=att_c),
            _demand_record(d_c2, "p-c", created_at="2026-12-24T10:10:32Z",
                           search_reason="template_search_unavailable:_RetrainFailure:registry request failed: timed out",
                           attempts={}),
        ]),
    }
    report = _run_with_details(packets, details)
    assert report["verdict"] == "failed"
    assert set(report["failed_personas"]) == {"p-a", "p-b"}

    # p-a and p-b: old legacy primary rows push eval_outcome_span past 3 cycles -> failed evaluation_rejected (not search_only)
    reg_a = stage(report, "p-a", "registered")
    assert reg_a["status"] == "failed" and reg_a["reason"] == "stalled:evaluation_rejected:real_backtest_validation"
    ev_a = reg_a["values"]["owner_evidence"]
    assert (ev_a["fresh_latest"], ev_a["fresh_total"], ev_a["reused_latest"], ev_a["legacy_undated_attempt_day"]) == (1, 2, 0, 1)
    assert ev_a["search_reason"] == "template_search_unavailable:market_evaluation_over_memory"
    assert ev_a["last_evidence"]["template_id"] == "qlib_alpha158:BETA10"

    reg_b = stage(report, "p-b", "registered")
    assert reg_b["status"] == "failed" and reg_b["reason"] == "stalled:evaluation_rejected:real_backtest_validation"
    ev_b = reg_b["values"]["owner_evidence"]
    assert (ev_b["fresh_latest"], ev_b["fresh_total"], ev_b["reused_latest"], ev_b["legacy_undated_attempt_day"]) == (8, 9, 1, 1)
    assert ev_b["search_reason"] == "run_time_budget_exhausted"

    # p-c: active fresh evaluations inside 3-cycle window -> pending, NEVER registered/visible/running passed
    p_c = next(p for p in report["personas"] if p["persona_id"] == "p-c")
    assert p_c["verdict"] == "pending"
    reg_c = stage(report, "p-c", "registered")
    assert reg_c["status"] == "pending" and reg_c["reason"] == "evaluation_rejected:real_backtest_validation"
    assert stage(report, "p-c", "candidate_visible")["status"] == "pending"
    assert stage(report, "p-c", "running")["status"] == "pending"
    assert p_c["operational_status"] == {
        "demand_progress": "active_evaluation_rejected",
        "registration": "pending",
        "candidate_visibility": "pending",
        "final_membership": "pending",
    }
    ev_c, ev_c2 = reg_c["values"]["open_demands"]
    assert (ev_c["fresh_latest"], ev_c["fresh_total"], ev_c["reused_latest"], ev_c["reused_total"]) == (5, 5, 9, 9)
    assert (ev_c2["demand_id"], ev_c2["fresh_total"], ev_c2["search_reason"]) == (
        d_c2, 0, "template_search_unavailable:registry_timeout",
    )

    # All 4 open demands (with memory/time/registry reasons), STALLED lines, and VERDICT appear in 2000-char tail
    tail = probe.render(report)[-2000:]
    assert "STALLED p-a at registered reason=stalled:evaluation_rejected:real_backtest_validation" in tail
    assert "STALLED p-b at registered reason=stalled:evaluation_rejected:real_backtest_validation" in tail
    for did, reason in (
        (d_a, "market_evaluation_over_memory"),
        (d_b, "run_time_budget_exhausted"),
        (d_c, "run_time_budget_exhausted"),
        (d_c2, "registry_timeout"),
    ):
        assert did in tail and reason in tail, (did, reason, tail)
    assert "VERDICT failed failed=p-a,p-b" in tail


def test_active_evaluation_never_resets_budget_past_three_weekday_cycles():
    # Fresh daily rejections Mon 12-21 -> Thu 12-24 (span=3, pending); Fri 12-25 (span=4, failed even with new rejection!)
    days = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"]
    packets = [_traced_packet("p1", d) for d in days]
    atts = {f"a-{i}": _fresh_attempt(f"a-{i}", f"qlib_alpha158:T{i}", "rd-1", "p1", day=d)
            for i, d in enumerate(days)}
    r_pending = _run_with_details(
        packets[:4],
        {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                  attempts={k: v for k, v in atts.items() if v["attempt_day"] <= "2026-12-24"})],
                            snapshot_at="2026-12-24T12:00:00Z")},
        now=datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc),
    )
    assert r_pending["verdict"] == "pending"
    assert stage(r_pending, "p1", "registered")["reason"] == "evaluation_rejected:real_backtest_validation"

    r_failed = _run_with_details(
        packets,
        {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted", attempts=atts)])},
        now=HOSTED_NOW,
    )
    assert r_failed["verdict"] == "failed"
    assert stage(r_failed, "p1", "registered")["reason"] == "stalled:evaluation_rejected:real_backtest_validation"
    assert stage(r_failed, "p1", "registered")["values"]["owner_evidence"]["eval_outcome_span"] == 4


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
def test_secondary_demand_failure_is_not_suppressed_by_primary_active_or_approved(order):
    # Primary active pending evaluation cannot hide secondary stalled registry timeout (both orders)
    packets = [_traced_packet("p1", "2026-12-25", demands=order)]
    details = {"p1": _detail_body("p1", [
        _demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                       attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")}),
        _demand_record("rd-2", "p1", created_at="2026-12-15T10:00:00Z",
                       search_reason="template_search_unavailable:_RetrainFailure:registry timed out", attempts={}),
    ])}
    report = _run_with_details(packets, details)
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"]
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed"
    if order[0] == "rd-1":
        assert reg["reason"] == "stalled:secondary_demand:rd-2:search_unavailable"
    else:
        assert reg["reason"] == "stalled:template_search_unavailable:registry_timeout"
    tail = probe.render(report)[-2000:]
    assert "rd-2" in tail and "registry_timeout" in tail

    # Primary approved registration cannot hide secondary expired open demand (both orders)
    app_packets, app_history = candidate_cycles()
    app_packets[-1]["pool_autonomy"]["orient"]["open_demands"] = list(order)
    app_packets[-1]["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-2"] = []
    app_details = {"p1": _detail_body("p1", [
        _demand_record("rd-1", "p1", attempts={}),
        _demand_record("rd-2", "p1", created_at="2026-11-20T10:00:00Z", expires_at="2026-12-08T10:00:00Z", attempts={}),
    ], snapshot_at="2026-12-09T12:00:00Z")}
    app_report = _run_with_details(app_packets, app_details, now=NOW, history=app_history)
    assert app_report["verdict"] == "failed" and app_report["failed_personas"] == ["p1"]
    app_reg = stage(app_report, "p1", "registered")
    assert app_reg["status"] == "failed"
    if order[0] == "rd-1":
        assert app_reg["reason"] == "stalled:secondary_demand:rd-2:expired"
    else:
        assert app_reg["reason"] == "stalled:demand_expired"


@pytest.mark.parametrize("case,attempts,expected_reason", [
    ("reused_only", {"r1": _reused_attempt("r1", "t:1", "rd-1", day="2026-12-25")}, "stalled:search_only"),
    ("duplicate_template_old", {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-18"),
        "a2": _fresh_attempt("a2", "t:1", "rd-1", day="2026-12-25"),
    }, "stalled:no_new_evaluations"),
    ("duplicate_gate_run_id", {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-18", gate_run_id="same-gate"),
        "a2": _fresh_attempt("a2", "t:2", "rd-1", day="2026-12-25", gate_run_id="same-gate"),
    }, "stalled:no_new_evaluations"),
    ("stale_eval_no_new", {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-18"),
    }, "stalled:no_new_evaluations"),
    ("future_attempt_day", {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-29"),
    }, "stalled:search_only"),
    ("redated_stale_gate_ts", {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_ts="2026-12-15T10:00:00Z"),
    }, "stalled:search_only"),
    ("pre_demand_receipt", {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-07", gate_ts="2026-12-07T10:00:00Z"),
    }, "stalled:search_only"),
    ("unrelated_demand_ref", {
        "a1": _fresh_attempt("a1", "t:1", "rd-other", day="2026-12-25"),
    }, "stalled:search_only"),
    ("not_paper_only", {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", paper_only=False),
    }, "stalled:search_only"),
    ("compacted_without_gate", {
        "a1": {"template_id": "t:1", "family_id": "f", "dataset_id": "d", "demand_ref": "rd-1",
               "persona_id": "p1", "tenant_id": "t1", "paper_only": True, "compacted": True,
               "status": "rejected", "attempt_day": "2026-12-25"},
    }, "stalled:search_only"),
    ("missing_gate_run_id", {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_run_id=""),
    }, "stalled:search_only"),
    ("unverified_rbv_missing_checks", {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", backtest_run_id=False, checks=False, failed_checks=[]),
    }, "stalled:search_only"),
    ("non_numerical_criterion", {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", criterion_id="schema_validity"),
    }, "stalled:gate_rejected:schema_validity"),
    ("undated_missing_gate_ts", {
        "a1": {**_fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", include_attempt_day=False),
               "gate": {"gate_run_id": "g1", "candidate_id": "a1", "admission_status": "rejected",
                        "results": [{"criterion_id": "real_backtest_validation", "passed": False,
                                     "details": {"backtest_run_id": "bt-1", "failed_checks": ["oos"]}}]}},
    }, "stalled:search_only"),
])
def test_unverified_or_non_progress_attempts_never_manufacture_progress(case, attempts, expected_reason):
    packets = [_traced_packet("p1", d) for d in ("2026-12-18", "2026-12-25")]
    details = {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                        attempts=attempts)])}
    report = _run_with_details(packets, details)
    reg = stage(report, "p1", "registered")
    assert reg["reason"] == expected_reason, (case, reg)
    assert reg["status"] == "failed" and report["verdict"] == "failed"
    assert stage(report, "p1", "candidate_visible")["status"] != "passed"


@pytest.mark.parametrize("bad_detail,expected_reason", [
    (ReadFailed("http_503"), "unreadable:persona_detail:http_503"),
    (ReadFailed("response_too_large"), "unreadable:persona_detail:response_too_large"),
    (_detail_body("p1", [], surface={"status": "unavailable", "source": "research_owner", "reason": "owner_down",
                                     "snapshot_at": HOSTED_NOW.isoformat().replace("+00:00", "Z")}),
     "unreadable:open_demands_unavailable:owner_down"),
    (_detail_body("p1", [], surface={"status": "ok", "source": "cache", "snapshot_at": HOSTED_NOW.isoformat().replace("+00:00", "Z")}),
     "unreadable:open_demands_source_unverified"),
    (_detail_body("p1", [], snapshot_at="2026-12-28T12:00:00Z"), "unreadable:open_demands_snapshot_future"),
    (_detail_body("p1", [], snapshot_at="2026-12-20T12:00:00Z"), "unreadable:open_demands_snapshot_stale"),
    (_detail_body("p1", [_demand_record("rd-1", "p1")], data_overrides={"id": "foreign-p"}),
     "unreadable:open_demands_identity_mismatch"),
    (_detail_body("p1", [_demand_record("rd-1", "p1")], data_overrides={"tenantId": "foreign-t"}),
     "unreadable:open_demands_identity_mismatch"),
    (_detail_body("p1", [_demand_record("rd-1", "foreign-p")]), "unreadable:open_demands_scope_mismatch"),
    (_detail_body("p1", [_demand_record("rd-1", "p1", tenant="foreign-t")]), "unreadable:open_demands_scope_mismatch"),
    (_detail_body("p1", [_demand_record("rd-1", "p1", attempts={
        "a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", tenant="foreign-t")})]),
     "unreadable:open_demands_attempt_scope_mismatch"),
    (_detail_body("p1", []), "unreadable:open_demand_missing"),
])
def test_detail_envelope_scope_and_freshness_fail_closed_without_leak(bad_detail, expected_reason):
    packets = [_traced_packet("p1", "2026-12-25")]
    report = _run_with_details(packets, {"p1": bad_detail})
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == expected_reason
    assert "foreign-" not in json.dumps(report)


def test_expired_exhausted_stale_cycle_admitted_unregistered_and_dead_letter_stay_failed():
    # 1. Expired open demand even with today's fresh rejections
    p_exp = _run_with_details(
        [_traced_packet("p1", "2026-12-25")],
        {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", expires_at="2026-12-25T10:00:00Z",
                                                  search_reason="run_time_budget_exhausted",
                                                  attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25")})])},
    )
    assert stage(p_exp, "p1", "registered")["reason"] == "stalled:demand_expired"

    # 2. Exhausted template search (search_completed with attempts)
    p_exh = _run_with_details(
        [_traced_packet("p1", "2026-12-25")],
        {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="search_completed",
                                                  attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25")})])},
    )
    assert stage(p_exh, "p1", "registered")["reason"] == "stalled:template_search_exhausted"

    # 3. Stale OODA cycle (> 2 weekday cycles before now)
    p_stale = _run_with_details(
        [_traced_packet("p1", "2026-12-21")],
        {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                  attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-21")})],
                            snapshot_at="2026-12-26T12:00:00Z")},
        now=HOSTED_NOW,
    )
    assert stage(p_stale, "p1", "registered")["reason"] == "stalled:stale_cycle"

    # 4. Admitted without registration past budget & approved missing from trace
    p_adm = _run_with_details(
        [_traced_packet("p1", "2026-12-25")],
        {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", attempts={
            "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-18", status="admitted",
                                 registration_error="TimeoutError:registry")})])},
    )
    assert stage(p_adm, "p1", "registered")["reason"] == "stalled:admitted_without_registration"
    p_adm_missing = _run_with_details(
        [_traced_packet("p1", "2026-12-25")],
        {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", attempts={
            "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", status="admitted",
                                 registration={"status": "approved"})})])},
    )
    assert stage(p_adm_missing, "p1", "registered")["reason"] == "unreadable:registration_readback"

    # 5. Dead-lettered consultation stays failed even with active fresh rejections inside budget
    p_dead = _run_with_details(
        [_traced_packet("p1", "2026-12-25", publication=DEAD)],
        {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                  attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25")})])},
    )
    assert p_dead["verdict"] == "failed"
    assert stage(p_dead, "p1", "registered")["status"] == "pending"
    assert stage(p_dead, "p1", "consultation")["status"] == "failed"

    # 6. Non-zero candidate_count with only failed gate rejections never marks candidate_visible passed
    p_cnt = _run_with_details(
        [_traced_packet("p1", "2026-12-25", count=1)],
        {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                  attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25")})])},
    )
    assert stage(p_cnt, "p1", "candidate_visible")["status"] != "passed"
    assert stage(p_cnt, "p1", "candidate_visible")["reason"] == "candidate_not_linked"


def test_detail_transport_is_bounded_readonly_and_respects_byte_limit(monkeypatch):
    monkeypatch.setenv("ACCEPTANCE_BFF_URL", "https://offline.invalid")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_ID", "viewer")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", "secret")
    calls = []
    app_packets, app_history = candidate_cycles("p-ok")
    active_packets = [_traced_packet("p-eval", "2026-12-25", demands=("rd-e",))]
    all_packets = app_packets + active_packets
    responses = {
        "/bff/auth/dev-login": {"access_token": "tok"},
        probe.PACKETS: body(all_packets),
        probe.BINDINGS: bindings_body([]),
        probe.PUBLISH_HISTORY.format(persona_id="p-ok"): app_history,
        probe.PUBLISH_HISTORY.format(persona_id="p-eval"): {"data": {"published": {}}},
        probe.PERSONA_DETAIL.format(persona_id="p-eval"): _detail_body(
            "p-eval", [_demand_record("rd-e", "p-eval", search_reason="run_time_budget_exhausted",
                                      attempts={"a1": _fresh_attempt("a1", "t:1", "rd-e", "p-eval", day="2026-12-25")})],
        ),
    }

    def offline(req, timeout):
        selector = req.selector
        calls.append((req.get_method(), selector, req.get_header("Authorization")))
        assert 0 < timeout <= probe.REQUEST_TIMEOUT_SECONDS
        return io.BytesIO(json.dumps(responses[selector]).encode())

    monkeypatch.setattr(urllib.request, "urlopen", offline)
    code = probe.main(now=HOSTED_NOW)
    assert code == 1  # p-ok missing runtime binding fails, p-eval pending
    assert all(m == "GET" and auth == "Bearer tok" for m, p, auth in calls if p != "/bff/auth/dev-login")
    detail_calls = [p for _, p, _ in calls if p.startswith("/bff/personas/") and "publish-history" not in p]
    assert detail_calls == ["/bff/personas/p-eval"]  # 1 GET for relevant persona, 0 for already-registered single-demand

    # Overflow byte limit on persona detail fails closed with unreadable:persona_detail:response_too_large
    def overflow(req, timeout):
        if req.selector == "/bff/personas/p-eval":
            return io.BytesIO(b"x" * (probe.MAX_RESPONSE_BYTES + 1))
        return io.BytesIO(json.dumps(responses[req.selector]).encode())

    monkeypatch.setattr(urllib.request, "urlopen", overflow)
    report = probe.check(lambda path: probe._request(urllib.request.Request("https://offline.invalid" + path)), HOSTED_NOW)
    assert stage(report, "p-eval", "registered")["reason"] == "unreadable:persona_detail:response_too_large"

    # HTTP 503 on persona detail fails closed with redacted unreadable:persona_detail:http_503
    def unavailable(req, timeout):
        if req.selector == "/bff/personas/p-eval":
            raise urllib.error.HTTPError(req.full_url, 503, "secret detail", {}, None)
        return io.BytesIO(json.dumps(responses[req.selector]).encode())

    monkeypatch.setattr(urllib.request, "urlopen", unavailable)
    report_503 = probe.check(lambda path: probe._request(urllib.request.Request("https://offline.invalid" + path)), HOSTED_NOW)
    assert stage(report_503, "p-eval", "registered")["reason"] == "unreadable:persona_detail:http_503"
    assert "secret detail" not in json.dumps(report_503)


def test_real_persona_pool_views_port_open_demands_shape_parity(monkeypatch):
    from services.control_plane.bff.ports import persona_pool as pool_port

    demand = _demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                            attempts={"a1": _fresh_attempt("a1", "qlib_alpha158:BETA10", "rd-1", "p1", day="2026-12-25")})
    monkeypatch.setenv("PANTHEON_PERSONA_API_URL", "http://persona-owner")
    monkeypatch.setenv("PANTHEON_RESEARCH_ORCHESTRATOR_API_URL", "http://research-owner")

    def http(url, method="GET", **kwargs):
        if "persona-demands" in url:
            return {"demands": [demand], "count": 1}
        raise urllib.error.HTTPError(url, 503, "not needed", None, io.BytesIO(b""))

    monkeypatch.setattr(pool_port, "http_request_json", http)

    class _ReadStore:
        ooda_management = type("O", (), {"ooda": type("P", (), {"get_surface_status": lambda self: {"status": "unavailable"}})()})()

    snap = HOSTED_NOW.isoformat().replace("+00:00", "Z")
    pool_data, surfaces = pool_port.PersonaPoolViewsPort(read_store=_ReadStore(), authorization="Bearer tok").read(
        "p1", "t1", snapshot_at=snap,
    )
    detail = {"data": {"id": "p1", "tenantId": "t1", "strategyPool": pool_data},
              "meta": {"snapshot_at": snap, "surfaces": surfaces}}
    report = _run_with_details([_traced_packet("p1", "2026-12-25")], {"p1": detail})
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "pending" and reg["reason"] == "evaluation_rejected:real_backtest_validation"
    assert reg["values"]["owner_evidence"]["fresh_latest"] == 1
    assert reg["values"]["owner_evidence"]["search_reason"] == "run_time_budget_exhausted"


def test_render_tail_preserves_all_stalled_and_verdict_under_many_demands():
    packets = [_traced_packet(f"p-{i}", "2026-12-25", demands=(f"rd-{i}-a", f"rd-{i}-b")) for i in range(6)]
    details = {
        f"p-{i}": _detail_body(f"p-{i}", [
            _demand_record(f"rd-{i}-a", f"p-{i}", expires_at="2026-12-20T00:00:00Z", attempts={}),
            _demand_record(f"rd-{i}-b", f"p-{i}", expires_at="2026-12-20T00:00:00Z", attempts={}),
        ])
        for i in range(6)
    }
    tail = probe.render(_run_with_details(packets, details))[-2000:]
    for i in range(6):
        assert f"STALLED p-{i} at registered" in tail
    assert "VERDICT failed failed=" in tail


@pytest.mark.parametrize("case,attempt,snapshot_at", [
    ("contradictory_source_task_id",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_metadata={"source_task_id": "rd-OTHER"}),
     None),
    ("contradictory_replication_status_passed",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", replication_status="passed"),
     None),
    ("contradictory_replication_status_pending",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", replication_status="pending"),
     None),
    ("contradictory_passed_all_required_true",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_metadata={"passed_all_required": True}),
     None),
    ("contradictory_backtest_summary_status_passed",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", backtest_run_id="bt-a1",
                    gate_metadata={"backtest_summary": {"backtest_run_id": "bt-a1", "status": "passed"}}),
     None),
    ("contradictory_backtest_summary_family_id",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", backtest_run_id="bt-a1",
                    gate_metadata={"backtest_summary": {"backtest_run_id": "bt-a1", "family_id": "template:other"}}),
     None),
    ("contradictory_backtest_summary_checks_all_true",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", backtest_run_id="bt-a1",
                    gate_metadata={"backtest_summary": {
                        "backtest_run_id": "bt-a1",
                        "checks": {"oos_sharpe_positive_after_costs": True},
                    }}),
     None),
    ("contradictory_backtest_summary_failed_checks_empty",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", backtest_run_id="bt-a1",
                    gate_metadata={"backtest_summary": {"backtest_run_id": "bt-a1", "failed_checks": []}}),
     None),
    ("attempt_day_shifted_later_than_gate_ts",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-22", gate_ts="2026-12-21T10:15:00Z"),
     None),
    ("contradictory_demand_ref",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_metadata={"demand_ref": "rd-OTHER"}),
     None),
    ("contradictory_candidate_id",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_metadata={"candidate_id": "other-a"}),
     None),
    ("contradictory_family_id_meta",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_metadata={"family_id": "template:other"}),
     None),
    ("contradictory_backtest_summary_run_id",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", backtest_run_id="bt-a1",
                    gate_metadata={"backtest_summary": {"backtest_run_id": "bt-other"}}),
     None),
    ("contradictory_details_family_id",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", rbv_family_id="template:other"),
     None),
    ("contradictory_details_status_passed",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", rbv_status="passed"),
     None),
    ("no_backtest_run_id_empty_checks",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", backtest_run_id=False, checks={},
                    failed_checks=("oos_sharpe_positive_after_costs",)),
     None),
    ("no_backtest_run_id_valid_checks",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", backtest_run_id=False,
                    checks={"oos_sharpe_positive_after_costs": False},
                    failed_checks=("oos_sharpe_positive_after_costs",)),
     None),
    ("empty_checks_with_run_id",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", backtest_run_id="bt-1", checks={},
                    failed_checks=("oos_sharpe_positive_after_costs",)),
     None),
    ("contradictory_checks_true_for_failed_check",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", backtest_run_id="bt-1",
                    checks={"oos_sharpe_positive_after_costs": True},
                    failed_checks=("oos_sharpe_positive_after_costs",)),
     None),
    ("non_bool_checks_value",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", backtest_run_id="bt-1",
                    checks={"oos_sharpe_positive_after_costs": 0},
                    failed_checks=("oos_sharpe_positive_after_costs",)),
     None),
    ("gate_ts_after_owner_snapshot",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_ts="2026-12-26T10:15:00Z"),
     "2026-12-25T14:00:00Z"),
])
def test_contradictory_scope_unsubstantiated_checks_and_post_snapshot_evidence_rejected(case, attempt, snapshot_at):
    packets = [_traced_packet("p1", d) for d in ("2026-12-18", "2026-12-25")]
    detail = _detail_body(
        "p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted", attempts={"a1": attempt})],
        snapshot_at=snapshot_at,
    )
    report = _run_with_details(packets, {"p1": detail}, now=HOSTED_NOW)
    reg = stage(report, "p1", "registered")
    assert report["verdict"] == "failed", (case, reg)
    assert reg["status"] == "failed" and reg["reason"] == "stalled:search_only", (case, reg)
    ev = reg["values"]["owner_evidence"]
    assert ev["fresh_latest"] == 0 and ev["unverified_attempts"] == 1, (case, ev)


@pytest.mark.parametrize("foreign_meta", [
    {"tenant_id": "foreign-tenant"},
    {"persona_id": "foreign-persona"},
])
def test_foreign_gate_metadata_scope_fails_closed_without_leak(foreign_meta):
    packets = [_traced_packet("p1", d) for d in ("2026-12-18", "2026-12-25")]
    att = _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_metadata=foreign_meta)
    detail = _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                attempts={"a1": att})])
    report = _run_with_details(packets, {"p1": detail}, now=HOSTED_NOW)
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == "unreadable:open_demands_attempt_scope_mismatch"
    assert "foreign-" not in json.dumps(report)


def test_matching_source_task_id_legacy_and_pre_snapshot_evidence_accepted():
    packets = [_traced_packet("p1", d) for d in ("2026-12-18", "2026-12-25")]
    # Matching source_task_id under snapshot 2026-12-25T14:00:00Z with gate_ts 2026-12-25T10:15:00Z
    att_ok = _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_ts="2026-12-25T10:15:00Z",
                            gate_metadata={"source_task_id": "rd-1",
                                           "backtest_summary": {"backtest_run_id": "bt-a1"}})
    r_ok = _run_with_details(
        packets,
        {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                  attempts={"a1": att_ok})],
                            snapshot_at="2026-12-25T14:00:00Z")},
        now=HOSTED_NOW,
    )
    assert r_ok["verdict"] == "pending"
    assert stage(r_ok, "p1", "registered")["values"]["owner_evidence"]["fresh_latest"] == 1

    # Valid legacy receipt without attempt_day, gate.metadata, and gate.replication_status still counts
    att_leg = _fresh_attempt("a-leg", "t:leg", "rd-1", day="2026-12-25", include_attempt_day=False,
                             replication_status=False)
    assert "metadata" not in att_leg["gate"] and "replication_status" not in att_leg["gate"]
    r_leg = _run_with_details(
        packets,
        {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                  attempts={"a-leg": att_leg})])},
        now=HOSTED_NOW,
    )
    assert r_leg["verdict"] == "pending"
    ev_leg = stage(r_leg, "p1", "registered")["values"]["owner_evidence"]
    assert ev_leg["fresh_latest"] == 1 and ev_leg["legacy_undated_attempt_day"] == 1

    # Exact writer-mirrored gate.metadata.backtest_summary matching details is accepted
    att_writer = _fresh_attempt(
        "a-w", "t:w", "rd-1", day="2026-12-25", backtest_run_id="bt-w",
        checks={"oos_sharpe_positive_after_costs": False},
        failed_checks=("oos_sharpe_positive_after_costs",),
        rbv_family_id="template:qlib_alpha158:beta",
        replication_status="failed",
        gate_metadata={
            "source_task_id": "rd-1",
            "passed_all_required": False,
            "backtest_summary": {
                "backtest_run_id": "bt-w",
                "status": "failed",
                "family_id": "template:qlib_alpha158:beta",
                "checks": {"oos_sharpe_positive_after_costs": False},
                "failed_checks": ["oos_sharpe_positive_after_costs"],
            },
        },
    )
    r_writer = _run_with_details(
        packets,
        {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                  attempts={"a-w": att_writer})])},
        now=HOSTED_NOW,
    )
    assert r_writer["verdict"] == "pending"
    assert stage(r_writer, "p1", "registered")["values"]["owner_evidence"]["fresh_latest"] == 1


def test_midnight_rollover_never_moves_stale_attempt_into_budget():
    packets = [_traced_packet("p1", d) for d in ("2026-12-18", "2026-12-25")]
    att = _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-21", gate_ts="2026-12-22T00:05:00Z")
    detail = _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                attempts={"a1": att})])
    report = _run_with_details(packets, {"p1": detail}, now=HOSTED_NOW)
    reg = stage(report, "p1", "registered")
    assert report["verdict"] == "failed"
    assert reg["status"] == "failed" and reg["reason"] == "stalled:no_new_evaluations"
    assert reg["values"]["owner_evidence"]["last_qualifying_day"] == "2026-12-21"


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
def test_no_search_attempt_budget_is_order_independent_across_open_demands(order):
    # Dec 22-25: both open, discovery only for rd-1 with one valid Dec 25 rejection,
    # rd-2 created Dec 22 09Z has_search=False (3 weekday cycles > 2-cycle no-search budget).
    days = ("2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25")
    packets = []
    for day in days:
        pk = _traced_packet("p1", day, demands=order)
        pk["pool_autonomy"]["act"]["discovery"] = [
            {"demand_id": "rd-1", "matched": 0, "reason": None, "actions": []}
        ]
        packets.append(pk)
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-22T09:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")}),
        _demand_record("rd-2", "p1", created_at="2026-12-22T09:00:00Z", has_search=False),
    ])

    # With owner detail
    r_detail = _run_with_details(packets, {"p1": detail}, now=HOSTED_NOW)
    assert r_detail["verdict"] == "failed" and r_detail["failed_personas"] == ["p1"]
    s_det = stage(r_detail, "p1", "search_attempted")
    assert s_det["status"] == "failed" and s_det["reason"] == "stalled:no_search_attempt"
    assert s_det["values"]["demand_id"] == "rd-2"
    assert s_det["values"]["weekday_cycles"] == 3 and s_det["values"]["budget"] == 2

    # Without owner detail
    r_no_detail = probe.judge(
        body(packets), lambda pid: {"data": {"published": {}}}, bindings_body([]), HOSTED_NOW,
    )
    assert r_no_detail["verdict"] == "failed" and r_no_detail["failed_personas"] == ["p1"]
    s_nod = stage(r_no_detail, "p1", "search_attempted")
    assert s_nod["status"] == "failed" and s_nod["reason"] == "stalled:no_search_attempt"
    assert s_nod["values"]["demand_id"] == "rd-2"
    assert s_nod["values"]["weekday_cycles"] == 3 and s_nod["values"]["budget"] == 2

    # Single Dec 25 packet with owner detail showing rd-2 created Dec 22 09Z and no search
    r_single = _run_with_details([packets[-1]], {"p1": detail}, now=HOSTED_NOW)
    assert r_single["verdict"] == "failed" and r_single["failed_personas"] == ["p1"]
    s_single = stage(r_single, "p1", "search_attempted")
    assert s_single["status"] == "failed" and s_single["reason"] == "stalled:no_search_attempt"
    assert s_single["values"]["demand_id"] == "rd-2"
    assert s_single["values"]["weekday_cycles"] == 3 and s_single["values"]["budget"] == 2

    # Positive control inside 2-cycle no-search budget (Dec 22-24 at 2026-12-24T12:00Z)
    detail_24 = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-22T09:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-24")}),
        _demand_record("rd-2", "p1", created_at="2026-12-22T09:00:00Z", has_search=False),
    ], snapshot_at="2026-12-24T12:00:00Z")
    r_ok = _run_with_details(packets[:3], {"p1": detail_24}, now=datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc))
    assert r_ok["verdict"] == "pending" and r_ok["failed_personas"] == []


@pytest.mark.parametrize("with_detail", [False, True])
def test_same_demand_mixed_approved_and_missing_readback_fails_while_preserving_running_proof(with_detail):
    cycles, history = candidate_cycles()
    dec01 = _traced_packet("p1", "2026-12-01", demands=("rd-1",))
    packets = [dec01] + cycles
    for pk in packets:
        pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-1"] = [
            {"status": "approved", "attempt_id": "art-1", "registry_id": "art-1", "candidate_ref": "art-1",
             "approval_decision_id": "apv-1", "baseline_ref": "apv-1"},
            {"attempt_id": "art-2", "status": "missing_readback"},
        ]
    binding = {"runtime_id": "rt-1", "status": "active", "artifact_id": "env-1", "artifact_version": "v7",
               "capital_pool_id": "cp-1", "deployment_mode": "paper"}
    if with_detail:
        detail = _detail_body("p1", [
            _demand_record("rd-1", "p1", created_at="2026-12-01T10:00:00Z", attempts={}),
        ], snapshot_at="2026-12-09T12:00:00Z")
        report = _run_with_details(packets, {"p1": detail}, now=NOW,
                                   bindings=bindings_body([binding]), history=history)
    else:
        report = run(packets, history=history, bindings=bindings_body([binding]))
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"]
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == "unreadable:registration_readback"
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(report, "p1", downstream)["status"] == "passed", (with_detail, downstream)
    ops = report["personas"][0]["operational_status"]
    assert ops["registration"] == "failed" and ops["final_membership"] == "passed"

    # Positive control: approved + registration_refused (no missing_readback) -> all 9 pass
    if not with_detail:
        refused_packets = [dec01] + [dict(pk) for pk in cycles]
        refused_packets = json.loads(json.dumps(refused_packets))
        for pk in refused_packets:
            pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-1"] = [
                {"status": "approved", "attempt_id": "art-1", "registry_id": "art-1", "candidate_ref": "art-1",
                 "approval_decision_id": "apv-1", "baseline_ref": "apv-1"},
                {"attempt_id": "art-2", "status": "registration_refused"},
            ]
        r_pass = run(refused_packets, history=history, bindings=bindings_body([binding]))
        assert r_pass["verdict"] == "passed"
        assert [s["status"] for s in r_pass["personas"][0]["stages"]] == ["passed"] * 9

        # Within-budget control: Dec 4-8 (2 weekday cycles <= 3) stays pending at registered, running passed
        short_packets = json.loads(json.dumps(cycles))
        for pk in short_packets:
            pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-1"] = [
                {"status": "approved", "attempt_id": "art-1", "registry_id": "art-1", "candidate_ref": "art-1",
                 "approval_decision_id": "apv-1", "baseline_ref": "apv-1"},
                {"attempt_id": "art-2", "status": "missing_readback"},
            ]
        r_pend = run(short_packets, history=history, bindings=bindings_body([binding]))
        assert r_pend["verdict"] == "pending" and r_pend["failed_personas"] == []
        assert stage(r_pend, "p1", "registered")["status"] == "pending"
        assert stage(r_pend, "p1", "registered")["reason"] == "unreadable:registration_readback"
        assert stage(r_pend, "p1", "running")["status"] == "passed"


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
@pytest.mark.parametrize("with_detail", [True, False])
def test_secondary_missing_readback_fails_regardless_of_order_preserving_running_proof(order, with_detail):
    cycles, history = candidate_cycles()
    dec02 = _traced_packet("p1", "2026-12-02", demands=order)
    packets = [dec02] + cycles
    for pk in packets:
        pk["pool_autonomy"]["orient"]["open_demands"] = list(order)
        pk["pool_autonomy"]["orient"]["registration_trace"]["demands"].setdefault("rd-2", [])
    packets[-1]["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-2"] = [
        {"attempt_id": "art-X", "status": "missing_readback"}
    ]
    binding = {"runtime_id": "rt-1", "status": "active", "artifact_id": "env-1", "artifact_version": "v7",
               "capital_pool_id": "cp-1", "deployment_mode": "paper"}
    if with_detail:
        detail = _detail_body("p1", [
            _demand_record("rd-1", "p1", created_at="2026-12-01T10:00:00Z", attempts={}),
            _demand_record("rd-2", "p1", created_at="2026-12-01T10:00:00Z", attempts={
                "art-X": _fresh_attempt("art-X", "t:x", "rd-2", "p1", day="2026-12-08",
                                        status="admitted", registration_error="TimeoutError"),
            }),
        ], snapshot_at="2026-12-09T12:00:00Z")
        report = _run_with_details(packets, {"p1": detail}, now=NOW,
                                   bindings=bindings_body([binding]), history=history)
    else:
        report = run(packets, history=history, bindings=bindings_body([binding]))
    assert report["verdict"] == "failed"
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == "unreadable:registration_readback"
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(report, "p1", downstream)["status"] == "passed", (order, with_detail, downstream)
    ops = report["personas"][0]["operational_status"]
    assert ops["registration"] == "failed" and ops["final_membership"] == "passed"


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
@pytest.mark.parametrize("sec_status", ["registration_refused", "registration_failed"])
def test_secondary_registration_failure_past_budget_fails_regardless_of_order_preserving_running_proof(order, sec_status):
    cycles, history = candidate_cycles()
    early = [_traced_packet("p1", d, demands=order) for d in ("2026-12-01", "2026-12-02")]
    packets = early + cycles
    for pk in packets:
        pk["pool_autonomy"]["orient"]["open_demands"] = list(order)
        pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-2"] = [
            {"attempt_id": "art-Y", "status": sec_status}
        ]
    binding = {"runtime_id": "rt-1", "status": "active", "artifact_id": "env-1", "artifact_version": "v7",
               "capital_pool_id": "cp-1", "deployment_mode": "paper"}
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-01T10:00:00Z", attempts={}),
        _demand_record("rd-2", "p1", created_at="2026-12-01T10:00:00Z", attempts={}),
    ], snapshot_at="2026-12-09T12:00:00Z")
    report = _run_with_details(packets, {"p1": detail}, now=NOW,
                               bindings=bindings_body([binding]), history=history)
    assert report["verdict"] == "failed"
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and sec_status in reg["reason"]
    assert stage(report, "p1", "running")["status"] == "passed"
    ops = report["personas"][0]["operational_status"]
    assert ops["registration"] == "failed" and ops["final_membership"] == "passed"


@pytest.mark.parametrize("trace_status", ["registration_failed", "registration_refused", "missing_readback"])
@pytest.mark.parametrize("with_detail", [True, False])
def test_stale_cycle_fails_independently_of_detail_trigger(trace_status, with_detail):
    pk = _traced_packet("p1", "2026-12-18")
    pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-1"] = [
        {"attempt_id": "art-1", "status": trace_status}
    ]
    if with_detail:
        report = _run_with_details(
            [pk],
            {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", attempts={})])},
            now=HOSTED_NOW,
        )
    else:
        report = probe.judge(
            body([pk]), lambda pid: {"data": {"published": {}}}, bindings_body([]), HOSTED_NOW,
        )
    assert report["verdict"] == "failed"
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == "stalled:stale_cycle"
    assert reg["values"]["weekday_cycles"] == 5


def test_empty_search_completed_exhausted_fails_with_zero_attempts():
    pk = _traced_packet("p1", "2026-12-25")
    detail = _detail_body("p1", [_demand_record(
        "rd-1", "p1", search_reason="search_completed", attempts={}, excluded_by_reason={},
    )])
    report = _run_with_details([pk], {"p1": detail}, now=HOSTED_NOW)
    reg = stage(report, "p1", "registered")
    assert report["verdict"] == "failed"
    assert reg["status"] == "failed" and reg["reason"] == "stalled:template_search_exhausted"


def test_stale_cycle_fails_incomplete_approved_chain_but_preserves_completed_running_chain():
    # Incomplete Dec 18 packet with approved registration but pending consultation fails stalled:stale_cycle.
    pk = _traced_packet("p1", "2026-12-18", count=1)
    pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-1"] = [
        {"status": "approved", "attempt_id": "art-1", "registry_id": "art-1", "candidate_ref": "art-1",
         "approval_decision_id": "apv-1", "baseline_ref": "apv-1"}
    ]
    inc = probe.judge(body([pk]), lambda pid: {"data": {"published": {}}}, bindings_body([]), HOSTED_NOW)
    assert inc["verdict"] == "failed"
    assert stage(inc, "p1", "registered")["status"] == "passed"
    assert stage(inc, "p1", "consultation")["status"] == "failed"
    assert stage(inc, "p1", "consultation")["reason"] == "stalled:stale_cycle"
    assert stage(inc, "p1", "consultation")["values"]["weekday_cycles"] == 5

    # Completed 9-stage running chain stays passed even when evaluated at a later wall clock.
    cycles, history = candidate_cycles()
    binding = {"runtime_id": "rt-1", "status": "active", "artifact_id": "env-1", "artifact_version": "v7",
               "capital_pool_id": "cp-1", "deployment_mode": "paper"}
    done = probe.judge(body(cycles), lambda pid: history, bindings_body([binding]), HOSTED_NOW)
    assert done["verdict"] == "passed"
    assert [s["status"] for s in done["personas"][0]["stages"]] == ["passed"] * 9


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
def test_approved_not_visible_demand_fails_order_independently_against_active_rejection(order):
    # Over-budget: Dec 21 -> Dec 25 (4 weekday cycles > 3); rd-1 has fresh Dec 25 rejection,
    # rd-2 is approved with candidate_ref=None and count=0.
    packets = [_traced_packet("p1", d, demands=order, count=0) for d in ("2026-12-21", "2026-12-25")]
    for pk in packets:
        pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-2"] = [
            {"status": "approved", "attempt_id": "art-2", "registry_id": "art-2", "candidate_ref": None,
             "approval_decision_id": "apv-2", "baseline_ref": "apv-2"}
        ]
    details = {"p1": _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")}),
        _demand_record("rd-2", "p1", created_at="2026-12-21T08:00:00Z", attempts={}),
    ])}
    report = _run_with_details(packets, details, now=HOSTED_NOW)
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"]
    assert stage(report, "p1", "registered")["status"] == "pending"
    vis = stage(report, "p1", "candidate_visible")
    assert vis["status"] == "failed" and vis["reason"] == "stalled:registered_not_visible"
    assert vis["values"]["weekday_cycles"] == 4 and vis["values"]["budget"] == 3
    assert report["personas"][0]["first_stalled_stage"] == "candidate_visible"

    # Within-budget control: started Dec 22 -> Dec 25 (3 weekday cycles <= 3) stays pending in both orders.
    short_packets = [_traced_packet("p1", d, demands=order, count=0) for d in ("2026-12-22", "2026-12-25")]
    for pk in short_packets:
        pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-2"] = [
            {"status": "approved", "attempt_id": "art-2", "registry_id": "art-2", "candidate_ref": None,
             "approval_decision_id": "apv-2", "baseline_ref": "apv-2"}
        ]
    short_details = {"p1": _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-22T08:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")}),
        _demand_record("rd-2", "p1", created_at="2026-12-22T08:00:00Z", attempts={}),
    ])}
    short_report = _run_with_details(short_packets, short_details, now=HOSTED_NOW)
    assert short_report["verdict"] == "pending" and short_report["failed_personas"] == []
    short_vis = stage(short_report, "p1", "candidate_visible")
    assert short_vis["status"] == "pending" and short_vis["reason"] == "registered_not_visible"
    assert short_vis["values"]["weekday_cycles"] == 3 and short_vis["values"]["budget"] == 3


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
def test_untraced_owner_approval_on_approved_demand_fails_readback_preserving_running_proof(order):
    cycles, history = candidate_cycles()
    for pk in cycles:
        pk["pool_autonomy"]["orient"]["open_demands"] = list(order)
        pk["pool_autonomy"]["orient"]["candidate_count"] = 2
        pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-2"] = [
            {"status": "approved", "attempt_id": "art-2", "registry_id": "art-2", "candidate_ref": "art-2",
             "approval_decision_id": "apv-2", "baseline_ref": "apv-2"}
        ]
    binding = {"runtime_id": "rt-1", "status": "active", "artifact_id": "env-1", "artifact_version": "v7",
               "capital_pool_id": "cp-1", "deployment_mode": "paper"}
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-01T08:00:00Z", attempts={
            "art-3": _fresh_attempt("art-3", "t:3", "rd-1", "p1", day="2026-12-01",
                                    status="admitted", registration={"status": "approved"}),
        }),
        _demand_record("rd-2", "p1", created_at="2026-12-01T08:00:00Z", attempts={}),
    ], snapshot_at="2026-12-09T12:00:00Z")
    report = _run_with_details(cycles, {"p1": detail}, now=NOW,
                               bindings=bindings_body([binding]), history=history)
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"]
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == "unreadable:registration_readback"
    assert "art-1" in reg["values"]["visible_refs"]
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(report, "p1", downstream)["status"] == "passed", (order, downstream)
    ops = report["personas"][0]["operational_status"]
    assert ops["registration"] == "failed" and ops["candidate_visibility"] == "passed"
    assert ops["final_membership"] == "passed"

    # Positive control: once art-3 is also approved and visible in rd-1 trace, all 9 stages pass.
    traced_cycles = json.loads(json.dumps(cycles))
    for pk in traced_cycles:
        pk["pool_autonomy"]["orient"]["candidate_count"] = 3
        pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-1"].append(
            {"status": "approved", "attempt_id": "art-3", "registry_id": "art-3", "candidate_ref": "art-3",
             "approval_decision_id": "apv-3", "baseline_ref": "apv-3"}
        )
    passed = _run_with_details(traced_cycles, {"p1": detail}, now=NOW,
                               bindings=bindings_body([binding]), history=history)
    assert passed["verdict"] == "passed"
    assert [s["status"] for s in passed["personas"][0]["stages"]] == ["passed"] * 9


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
@pytest.mark.parametrize("bad_attempts,expected_reason", [
    ([], "unreadable:open_demands_payload_invalid"),
    ({"a-f": _fresh_attempt("a-f", "t:f", "rd-1", "p1", day="2026-12-25", tenant="foreign-secret-tenant")},
     "unreadable:open_demands_attempt_scope_mismatch"),
])
def test_corrupt_demand_payload_or_foreign_attempt_fails_redacted_order_independently_across_personas(
    order, bad_attempts, expected_reason,
):
    packets = [
        _traced_packet("p1", "2026-12-25", demands=order),
        _traced_packet("p2", "2026-12-25"),
    ]
    details = {
        "p1": _detail_body("p1", [
            _demand_record("rd-1", "p1", attempts=bad_attempts),
            _demand_record("rd-2", "p1", attempts={}),
        ]),
        "p2": _detail_body("p2", [
            _demand_record("rd-1", "p2", search_reason="run_time_budget_exhausted",
                           attempts={"a2": _fresh_attempt("a2", "t:2", "rd-1", "p2", day="2026-12-25")}),
        ]),
    }
    report = _run_with_details(packets, details, now=HOSTED_NOW)
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"]
    reg_p1 = stage(report, "p1", "registered")
    assert reg_p1["status"] == "failed" and reg_p1["reason"] == expected_reason
    assert len(next(p for p in report["personas"] if p["persona_id"] == "p1")["stages"]) == 9
    p2 = next(p for p in report["personas"] if p["persona_id"] == "p2")
    assert p2["verdict"] == "pending"
    assert stage(report, "p2", "registered")["reason"] == "evaluation_rejected:real_backtest_validation"
    assert "foreign-secret-tenant" not in json.dumps(report)
    assert "foreign-secret-tenant" not in probe.render(report)


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
@pytest.mark.parametrize("with_detail", [False, True])
def test_approved_not_visible_sibling_fails_even_with_visible_running_demand(order, with_detail):
    binding = {"runtime_id": "rt-1", "status": "active", "artifact_id": "env-1", "artifact_version": "v7",
               "capital_pool_id": "cp-1", "deployment_mode": "paper"}

    def _build(days, *, count=1, rd2_ref=None):
        cycles, history = candidate_cycles()
        base = [_traced_packet("p1", d, demands=order, count=count) for d in days] + cycles
        for pk in base:
            pk["pool_autonomy"]["orient"]["open_demands"] = list(order)
            pk["pool_autonomy"]["orient"]["candidate_count"] = count
            pk["pool_autonomy"]["act"]["discovery"] = [
                {"demand_id": d, "matched": 1, "reason": "matched", "actions": []} for d in order
            ]
            pk["pool_autonomy"]["orient"]["registration_trace"] = {
                "tenant_id": "t1",
                "demands": {
                    "rd-1": [{"status": "approved", "attempt_id": "art-1", "registry_id": "art-1",
                              "candidate_ref": "art-1", "approval_decision_id": "apv-1", "baseline_ref": "apv-1"}],
                    "rd-2": [{"status": "approved", "attempt_id": "art-2", "registry_id": "art-2",
                              "candidate_ref": rd2_ref, "approval_decision_id": "apv-2", "baseline_ref": "apv-2"}],
                },
            }
        return base, history

    def _eval(pkts, hist, *, created_at="2026-12-01T08:00:00Z"):
        if with_detail:
            detail = _detail_body("p1", [
                _demand_record("rd-1", "p1", created_at=created_at, attempts={}),
                _demand_record("rd-2", "p1", created_at=created_at, attempts={}),
            ], snapshot_at="2026-12-09T12:00:00Z")
            return _run_with_details(pkts, {"p1": detail}, now=NOW,
                                     bindings=bindings_body([binding]), history=hist)
        return run(pkts, history=hist, bindings=bindings_body([binding]))

    # Over budget: Dec 1 -> Dec 4 -> Dec 8 (5 weekday cycles > 3).
    pkts_over, hist_over = _build(["2026-12-01"], count=1, rd2_ref=None)
    r_over = _eval(pkts_over, hist_over)
    assert r_over["verdict"] == "failed" and r_over["failed_personas"] == ["p1"]
    assert r_over["personas"][0]["first_stalled_stage"] == "candidate_visible"
    vis_over = stage(r_over, "p1", "candidate_visible")
    assert vis_over["status"] == "failed" and vis_over["reason"] == "stalled:registered_not_visible"
    assert vis_over["values"]["weekday_cycles"] == 5 and vis_over["values"]["budget"] == 3
    assert vis_over["values"]["demand_id"] == "rd-2"
    assert vis_over["values"]["visible_refs"] == ["art-1"]
    for passed_stage in ("registered", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(r_over, "p1", passed_stage)["status"] == "passed", (order, with_detail, passed_stage)
    ops = r_over["personas"][0]["operational_status"]
    assert ops["candidate_visibility"] == "failed" and ops["final_membership"] == "passed"

    # Within budget: Dec 4 -> Dec 8 (2 weekday cycles <= 3) stays pending while keeping art-1 running proof.
    pkts_short, hist_short = _build([], count=1, rd2_ref=None)
    r_short = _eval(pkts_short, hist_short, created_at="2026-12-04T08:00:00Z")
    assert r_short["verdict"] == "pending" and r_short["failed_personas"] == []
    vis_short = stage(r_short, "p1", "candidate_visible")
    assert vis_short["status"] == "pending" and vis_short["reason"] == "registered_not_visible"
    assert vis_short["values"]["weekday_cycles"] <= 3 and vis_short["values"]["demand_id"] == "rd-2"
    assert vis_short["values"]["visible_refs"] == ["art-1"]
    assert stage(r_short, "p1", "running")["status"] == "passed"

    # Positive control: both demands visible with count=2 pass all 9 stages.
    pkts_ok, hist_ok = _build(["2026-12-01"], count=2, rd2_ref="art-2")
    r_ok = _eval(pkts_ok, hist_ok)
    assert r_ok["verdict"] == "passed" and r_ok["failed_personas"] == []
    assert [s["status"] for s in r_ok["personas"][0]["stages"]] == ["passed"] * 9


@pytest.mark.parametrize("gate_ts,expected_verdict,expected_reason,expected_span,expected_day", [
    ("2026-12-21T17:00:00Z", "failed", "stalled:no_new_evaluations", 4, "2026-12-21"),
    ("2026-12-22T01:00:00+08:00", "failed", "stalled:no_new_evaluations", 4, "2026-12-21"),
    ("2026-12-22T10:00:00+08:00", "pending", "evaluation_rejected:real_backtest_validation", 3, "2026-12-22"),
])
def test_legacy_gate_timestamp_offset_normalized_to_utc(
    gate_ts, expected_verdict, expected_reason, expected_span, expected_day,
):
    packets = [_traced_packet("p1", d) for d in ("2026-12-21", "2026-12-25")]
    att = _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-21", gate_ts=gate_ts, include_attempt_day=False)
    detail = _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                attempts={"a1": att})])
    report = _run_with_details(packets, {"p1": detail}, now=HOSTED_NOW)
    assert report["verdict"] == expected_verdict
    reg = stage(report, "p1", "registered")
    assert reg["reason"] == expected_reason
    ev = reg["values"]["owner_evidence"]
    assert ev["last_qualifying_day"] == expected_day
    if expected_verdict == "failed":
        assert ev["since_last_eval"] == expected_span
    else:
        assert ev["eval_outcome_span"] == expected_span


@pytest.mark.parametrize("bad_days", [("2026-12-21", "2026-12-25"), ("2026-12-21",)])
def test_legacy_packet_contradictory_pool_persona_rejected_before_owner_detail(bad_days):
    packets = []
    for day in ("2026-12-21", "2026-12-25"):
        pk = packet("p1", day, demands=("rd-1",),
                    discovery=[{"demand_id": "rd-1", "matched": 0, "reason": None, "actions": []}])
        if day in bad_days:
            pk["pool_autonomy"]["persona_id"] = "foreign-p2"
        packets.append(pk)
    detail_called = []

    def detail_fn(pid):
        detail_called.append(pid)
        return _detail_body("p1", [_demand_record(
            "rd-1", "p1", search_reason="run_time_budget_exhausted",
            attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")},
        )])

    report = probe.judge(
        body(packets), lambda pid: {"data": {"published": {}}}, bindings_body([]),
        HOSTED_NOW, fetch_detail=detail_fn,
    )
    assert detail_called == []
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"]
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == "unreadable:registration_identity_mismatch"
    assert stage(report, "p1", "candidate_visible")["status"] != "passed"
    assert "foreign-p2" not in json.dumps(report)
    assert "foreign-p2" not in probe.render(report)

    # Positive control: valid legacy packets matching pool_autonomy.persona_id still use owner detail.
    valid_packets = [
        packet("p1", day, demands=("rd-1",),
               discovery=[{"demand_id": "rd-1", "matched": 0, "reason": None, "actions": []}])
        for day in ("2026-12-21", "2026-12-25")
    ]
    valid_detail = _detail_body("p1", [_demand_record(
        "rd-1", "p1", search_reason="run_time_budget_exhausted",
        attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")},
    )])
    r_ok = _run_with_details(valid_packets, {"p1": valid_detail}, now=HOSTED_NOW)
    assert r_ok["verdict"] == "pending"
    assert stage(r_ok, "p1", "registered")["reason"] == "evaluation_rejected:real_backtest_validation"
    assert stage(r_ok, "p1", "registered")["values"]["owner_evidence"]["fresh_latest"] == 1


@pytest.mark.parametrize("case,det_ref,sum_ref", [
    ("mismatched_string_both", "vectorbt://backtest-runs/bt-2", "vectorbt://backtest-runs/bt-2"),
    ("mismatched_summary_only", "vectorbt://backtest-runs/bt-1", "vectorbt://backtest-runs/bt-2"),
    ("mismatched_dict_ref", {"artifact_type": "backtest_run", "uri": "backtest://bt-2", "run_id": "bt-2"}, None),
    ("empty_string_ref", "", None),
])
def test_contradictory_backtest_artifact_ref_rejected(case, det_ref, sum_ref):
    packets = [_traced_packet("p1", d) for d in ("2026-12-21", "2026-12-25")]
    meta = {"backtest_summary": {"backtest_run_id": "bt-1", "artifact_ref": sum_ref}} if sum_ref is not None else None
    att = _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", backtest_run_id="bt-1",
                         artifact_ref=det_ref, gate_metadata=meta)
    detail = _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                attempts={"a1": att})])
    report = _run_with_details(packets, {"p1": detail}, now=HOSTED_NOW)
    reg = stage(report, "p1", "registered")
    assert report["verdict"] == "failed", (case, reg)
    assert reg["status"] == "failed" and reg["reason"] == "stalled:search_only", (case, reg)
    ev = reg["values"]["owner_evidence"]
    assert ev["fresh_total"] == 0 and ev["unverified_attempts"] == 1, (case, ev)


def test_reused_backtest_run_id_not_counted_twice_and_matching_refs_accepted():
    packets = [_traced_packet("p1", d) for d in ("2026-12-21", "2026-12-25")]

    # Same-day reuse: two distinct templates and gate_run_ids sharing bt-1 count as fresh=1, duplicate=1.
    same_day = {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_run_id="gate-1", backtest_run_id="bt-1"),
        "a2": _fresh_attempt("a2", "t:2", "rd-1", day="2026-12-25", gate_run_id="gate-2", backtest_run_id="bt-1"),
    }
    r_same = _run_with_details(
        packets, {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                           attempts=same_day)])}, now=HOSTED_NOW,
    )
    ev_same = stage(r_same, "p1", "registered")["values"]["owner_evidence"]
    assert (ev_same["fresh_total"], ev_same["fresh_latest"], ev_same["duplicate_attempts"]) == (1, 1, 1)

    # Cross-day reuse: Dec 18 bt-1 reused on Dec 25 with new template/gate fails stalled:no_new_evaluations.
    cross_day = {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-18", gate_run_id="gate-1", backtest_run_id="bt-1"),
        "a2": _fresh_attempt("a2", "t:2", "rd-1", day="2026-12-25", gate_run_id="gate-2", backtest_run_id="bt-1"),
    }
    r_cross = _run_with_details(
        packets, {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                           attempts=cross_day)])}, now=HOSTED_NOW,
    )
    assert r_cross["verdict"] == "failed"
    assert stage(r_cross, "p1", "registered")["reason"] == "stalled:no_new_evaluations"
    ev_cross = stage(r_cross, "p1", "registered")["values"]["owner_evidence"]
    assert (ev_cross["fresh_total"], ev_cross["fresh_latest"], ev_cross["duplicate_attempts"]) == (1, 0, 1)

    # Positive control: distinct backtest_run_ids with matching string and dict artifact_refs count as fresh=2.
    dict_ref = {"artifact_type": "backtest_run", "uri": "backtest://bt-2", "run_id": "bt-2"}
    distinct = {
        "a1": _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_run_id="gate-1", backtest_run_id="bt-1",
                             artifact_ref="vectorbt://backtest-runs/bt-1",
                             gate_metadata={"backtest_summary": {"backtest_run_id": "bt-1",
                                                                 "artifact_ref": "vectorbt://backtest-runs/bt-1"}}),
        "a2": _fresh_attempt("a2", "t:2", "rd-1", day="2026-12-25", gate_run_id="gate-2", backtest_run_id="bt-2",
                             artifact_ref=dict_ref,
                             gate_metadata={"backtest_summary": {"backtest_run_id": "bt-2",
                                                                 "artifact_ref": dict_ref}}),
    }
    r_ok = _run_with_details(
        packets, {"p1": _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                           attempts=distinct)])}, now=HOSTED_NOW,
    )
    assert r_ok["verdict"] == "pending"
    ev_ok = stage(r_ok, "p1", "registered")["values"]["owner_evidence"]
    assert (ev_ok["fresh_total"], ev_ok["fresh_latest"], ev_ok["duplicate_attempts"]) == (2, 2, 0)


def _screen_contribution_payload(
    screened_run_id="bt-a1",
    control_run_id="bt-a1-entry-only",
    *,
    status="screen_dropped",
    metric="oos_sharpe",
    screened_value=0.10,
    control_value=0.25,
    required=0.05,
    improvement=None,
    sharpe_improvement=None,
    boundary_symbols=("2330.TW", "2883.TW"),
    re_registration=None,
):
    diff = (screened_value - control_value) if improvement is None else improvement
    sc = {
        "rule": "screened out-of-sample after-cost result must exceed the same entry/exit rules over the whole boundary",
        "required_sharpe_improvement": required,
        "boundary_symbols": list(boundary_symbols),
        "screened_backtest_run_id": screened_run_id,
        "control_backtest_run_id": control_run_id,
        "comparison_metric": metric,
        "oos_improvement": diff,
        "status": status,
    }
    if metric == "oos_sharpe":
        sc["screened_oos_sharpe"] = screened_value
        sc["control_oos_sharpe"] = control_value
        sc["oos_sharpe_improvement"] = diff if sharpe_improvement is None else sharpe_improvement
    else:
        sc["screened_oos_sharpe"] = None
        sc["control_oos_sharpe"] = None
        sc["screened_oos_total_return"] = screened_value
        sc["control_oos_total_return"] = control_value
        sc["oos_sharpe_improvement"] = sharpe_improvement
    if re_registration is not None:
        sc["re_registration"] = re_registration
    return sc


def _screen_dropped_attempt(
    aid="a1",
    tid="t:1",
    did="rd-1",
    *,
    day="2026-12-25",
    run_id="bt-a1",
    screen_contribution=None,
    include_screen_contribution=True,
    summary_screen_contribution=None,
    include_summary_sc=False,
):
    att = _fresh_attempt(
        aid, tid, did, day=day, backtest_run_id=run_id,
        rbv_status="screen_dropped", checks=False, failed_checks=None,
    )
    if include_screen_contribution and screen_contribution is not None:
        att["gate"]["results"][0]["details"]["screen_contribution"] = screen_contribution
    if include_summary_sc:
        att["gate"]["metadata"] = {
            "source_task_id": did,
            "passed_all_required": False,
            "backtest_summary": {
                "backtest_run_id": run_id,
                "status": "screen_dropped",
                "screen_contribution": summary_screen_contribution,
            },
        }
    return att


def test_cross_tenant_applied_packet_fails_closed_without_false_pass_or_leak():
    # Exact Codex R5 replay 1: Dec 8 applied packet moved to t2 (both packet and trace tenant_id),
    # followed by Dec 9 t1 packet with approved trace and decide.kind=admit_trial but no applied receipt.
    cycles, history = candidate_cycles()
    foreign_dec8 = json.loads(json.dumps(cycles[1]))
    foreign_dec8["packet_id"] = "foreign-t2-dec8"
    foreign_dec8["tenant_id"] = "t2"
    foreign_dec8["pool_autonomy"]["orient"]["registration_trace"]["tenant_id"] = "t2"

    dec9_t1 = packet(
        "p1", "2026-12-09", count=1,
        decide={"kind": "admit_trial", "candidate_ref": "art-1"},
        receipts=[],
    )
    dec9_t1["pool_autonomy"]["orient"]["registration_trace"] = {
        "tenant_id": "t1",
        "demands": {"rd-1": [
            {"status": "approved", "attempt_id": "art-1", "registry_id": "art-1", "candidate_ref": "art-1",
             "approval_decision_id": "apv-1", "baseline_ref": "apv-1"}
        ]},
    }
    binding = {"runtime_id": "rt-1", "status": "active", "artifact_id": "env-1", "artifact_version": "v7",
               "capital_pool_id": "cp-1", "deployment_mode": "paper"}

    # Dec 9 alone is pending (never passed).
    alone = run([dec9_t1], history, bindings_body([binding]))
    assert alone["verdict"] == "pending"
    assert stage(alone, "p1", "admitted")["status"] == "pending"
    assert stage(alone, "p1", "published")["status"] == "pending"
    assert stage(alone, "p1", "running")["status"] == "pending"

    # Adding t2 Dec 8 packet fails closed without leaking t2 or its packet id.
    mixed = run([foreign_dec8, dec9_t1], history, bindings_body([binding]))
    assert mixed["verdict"] == "failed" and mixed["failed_personas"] == ["p1"]
    assert stage(mixed, "p1", "registered")["status"] == "failed"
    assert stage(mixed, "p1", "registered")["reason"] == "unreadable:registration_identity_mismatch"
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(mixed, "p1", downstream)["status"] == "pending", downstream
        assert stage(mixed, "p1", downstream)["reason"] == "not_reached", downstream
    assert "t2" not in json.dumps(mixed)
    assert "foreign-t2-dec8" not in json.dumps(mixed)
    assert "t2" not in probe.render(mixed)
    assert "foreign-t2-dec8" not in probe.render(mixed)

    # Same-day shadowed foreign packet must also fail closed without leak.
    shadowed = json.loads(json.dumps(dec9_t1))
    shadowed["packet_id"] = "foreign-shadowed-t2"
    shadowed["tenant_id"] = "t2"
    shadowed["producer"]["cron_run_at_ms"] -= 60_000
    shadowed["pool_autonomy"]["orient"]["registration_trace"]["tenant_id"] = "t2"
    r_shadowed = run([shadowed, dec9_t1], history, bindings_body([binding]))
    assert r_shadowed["verdict"] == "failed" and r_shadowed["failed_personas"] == ["p1"]
    assert stage(r_shadowed, "p1", "registered")["reason"] == "unreadable:registration_identity_mismatch"
    assert "foreign-shadowed-t2" not in json.dumps(r_shadowed)
    assert "t2" not in json.dumps(r_shadowed)

    # Foreign non-short packet cannot hide persona in out_of_scope.
    foreign_skip = packet("p1", "2026-12-09", short=(), demands=(), members=2)
    foreign_skip["packet_id"] = "foreign-skip-t2"
    foreign_skip["tenant_id"] = "t2"
    r_out = run([cycles[1], foreign_skip], history, bindings_body([binding]))
    assert r_out["verdict"] == "failed" and r_out["failed_personas"] == ["p1"]
    assert r_out["out_of_scope"] == []
    assert "foreign-skip-t2" not in json.dumps(r_out)
    assert "t2" not in json.dumps(r_out)

    # Corrupt registration_trace must not pass admitted/published/running from prior applied packet.
    corrupt_dec9 = json.loads(json.dumps(dec9_t1))
    corrupt_dec9["pool_autonomy"]["orient"]["registration_trace"]["tenant_id"] = "foreign-tenant"
    r_corrupt = run([cycles[1], corrupt_dec9], history, bindings_body([binding]))
    assert r_corrupt["verdict"] == "failed" and r_corrupt["failed_personas"] == ["p1"]
    assert stage(r_corrupt, "p1", "registered")["reason"] == "unreadable:registration_identity_mismatch"
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(r_corrupt, "p1", downstream)["status"] == "pending", downstream
    assert "foreign-tenant" not in json.dumps(r_corrupt)

    # Positive control: consistent t1 Dec 8 + Dec 9 packets pass all 9 stages.
    r_ok = run([cycles[1], dec9_t1], history, bindings_body([binding]))
    assert r_ok["verdict"] == "passed"
    assert [s["status"] for s in r_ok["personas"][0]["stages"]] == ["passed"] * 9


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
@pytest.mark.parametrize("gate2,bt2", [
    ("gate-a1", "bt-a1"),
    ("gate-a1", "bt-a2"),
    ("gate-a2", "bt-a1"),
])
def test_cross_demand_duplicate_underlying_receipts_fail_order_independently(order, gate2, bt2):
    # Exact Codex R5 replay 2: Dec 21/25 p1 with two demands created Dec 21 08Z, HOSTED_NOW,
    # sharing gate_run_id and/or backtest_run_id across demands without reused_from.
    packets = [_traced_packet("p1", d, demands=order) for d in ("2026-12-21", "2026-12-25")]
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25",
                                                      gate_run_id="gate-a1", backtest_run_id="bt-a1")}),
        _demand_record("rd-2", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a2": _fresh_attempt("a2", "t:2", "rd-2", "p1", day="2026-12-25",
                                                      gate_run_id=gate2, backtest_run_id=bt2)}),
    ])
    report = _run_with_details(packets, {"p1": detail}, now=HOSTED_NOW)
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"]
    by_id = {d["demand_id"]: d for d in stage(report, "p1", "registered")["values"]["open_demands"]}
    assert sum(d["fresh_total"] for d in by_id.values()) == 1
    assert (by_id["rd-1"]["fresh_total"], by_id["rd-1"]["duplicate_attempts"]) == (1, 0)
    assert (by_id["rd-2"]["fresh_total"], by_id["rd-2"]["duplicate_attempts"]) == (0, 1)


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
def test_cross_demand_distinct_underlying_receipts_stay_pending(order):
    packets = [_traced_packet("p1", d, demands=order) for d in ("2026-12-21", "2026-12-25")]
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25",
                                                      gate_run_id="gate-a1", backtest_run_id="bt-a1")}),
        _demand_record("rd-2", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a2": _fresh_attempt("a2", "t:2", "rd-2", "p1", day="2026-12-25",
                                                      gate_run_id="gate-a2", backtest_run_id="bt-a2")}),
    ])
    report = _run_with_details(packets, {"p1": detail}, now=HOSTED_NOW)
    assert report["verdict"] == "pending" and report["failed_personas"] == []
    by_id = {d["demand_id"]: d for d in stage(report, "p1", "registered")["values"]["open_demands"]}
    assert (by_id["rd-1"]["fresh_total"], by_id["rd-1"]["duplicate_attempts"]) == (1, 0)
    assert (by_id["rd-2"]["fresh_total"], by_id["rd-2"]["duplicate_attempts"]) == (1, 0)


@pytest.mark.parametrize("case,attempt", [
    ("missing_screen_contribution", _screen_dropped_attempt(include_screen_contribution=False)),
    ("contributes_other_run", _screen_dropped_attempt(
        screen_contribution={"status": "contributes", "screened_backtest_run_id": "other"},
    )),
    ("mismatched_screened_run_id", _screen_dropped_attempt(
        screen_contribution=_screen_contribution_payload(screened_run_id="bt-other"),
    )),
    ("missing_control_run_id", _screen_dropped_attempt(
        screen_contribution=_screen_contribution_payload(control_run_id=""),
    )),
    ("identical_control_run_id", _screen_dropped_attempt(
        screen_contribution=_screen_contribution_payload(control_run_id="bt-a1"),
    )),
    ("improvement_exceeds_required", _screen_dropped_attempt(
        screen_contribution=_screen_contribution_payload(screened_value=0.40, control_value=0.25, required=0.05),
    )),
    ("arithmetic_mismatch", _screen_dropped_attempt(
        screen_contribution=_screen_contribution_payload(screened_value=0.10, control_value=0.25, improvement=0.01),
    )),
    ("bool_metric_value", _screen_dropped_attempt(
        screen_contribution=_screen_contribution_payload(screened_value=False, control_value=0.25, improvement=-0.25),
    )),
    ("nan_metric_value", _screen_dropped_attempt(
        screen_contribution=_screen_contribution_payload(screened_value=float("nan"), control_value=0.25, improvement=0.0),
    )),
    ("contradictory_summary_screen_contribution", _screen_dropped_attempt(
        screen_contribution=_screen_contribution_payload(),
        summary_screen_contribution=_screen_contribution_payload(status="contributes"),
        include_summary_sc=True,
    )),
    ("total_return_positive_improvement", _screen_dropped_attempt(
        screen_contribution=_screen_contribution_payload(
            metric="oos_total_return", screened_value=0.05, control_value=0.02,
        ),
    )),
    ("re_registration_wrong_flag", _screen_dropped_attempt(
        screen_contribution=_screen_contribution_payload(
            re_registration={"screen_dropped": False, "backtest_run_id": "bt-a1-entry-only"},
        ),
    )),
])
def test_screen_dropped_rejects_missing_or_contradictory_evidence(case, attempt):
    packets = [_traced_packet("p1", d) for d in ("2026-12-21", "2026-12-25")]
    detail = _detail_body("p1", [_demand_record(
        "rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
        attempts={"a1": attempt},
    )])
    report = _run_with_details(packets, {"p1": detail}, now=HOSTED_NOW)
    reg = stage(report, "p1", "registered")
    assert report["verdict"] == "failed", (case, reg)
    assert reg["status"] == "failed" and reg["reason"] == "stalled:search_only", (case, reg)
    ev = reg["values"]["owner_evidence"]
    assert ev["fresh_total"] == 0 and ev["unverified_attempts"] == 1, (case, ev)


def test_screen_dropped_accepts_genuine_sharpe_and_total_return_controls():
    packets = [_traced_packet("p1", d) for d in ("2026-12-21", "2026-12-25")]

    sc_sharpe = _screen_contribution_payload(
        metric="oos_sharpe", screened_value=0.10, control_value=0.25, required=0.05,
        re_registration={"candidate_kind": "entry_only", "screen_dropped": True, "backtest_run_id": "bt-a1-entry-only"},
    )
    att_sharpe = _screen_dropped_attempt(
        screen_contribution=sc_sharpe, summary_screen_contribution=sc_sharpe, include_summary_sc=True,
    )
    r_sharpe = _run_with_details(
        packets,
        {"p1": _detail_body("p1", [_demand_record(
            "rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
            attempts={"a1": att_sharpe},
        )])},
        now=HOSTED_NOW,
    )
    assert r_sharpe["verdict"] == "pending" and r_sharpe["failed_personas"] == []
    reg_s = stage(r_sharpe, "p1", "registered")
    assert reg_s["reason"] == "evaluation_rejected:real_backtest_validation:screen_dropped"
    assert reg_s["values"]["owner_evidence"]["fresh_total"] == 1

    sc_ret = _screen_contribution_payload(
        metric="oos_total_return", screened_value=-0.02, control_value=0.03,
    )
    att_ret = _screen_dropped_attempt(screen_contribution=sc_ret)
    r_ret = _run_with_details(
        packets,
        {"p1": _detail_body("p1", [_demand_record(
            "rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
            attempts={"a1": att_ret},
        )])},
        now=HOSTED_NOW,
    )
    assert r_ret["verdict"] == "pending" and r_ret["failed_personas"] == []
    reg_r = stage(r_ret, "p1", "registered")
    assert reg_r["reason"] == "evaluation_rejected:real_backtest_validation:screen_dropped"
    assert reg_r["values"]["owner_evidence"]["fresh_total"] == 1


def _act_created_packet(*, decide_kind="open_demand", receipt=None, include_rd2_in_orient=False):
    pk = _traced_packet("p1", "2026-12-25", demands=("rd-1",))
    if include_rd2_in_orient:
        pk["pool_autonomy"]["orient"]["open_demands"] = ["rd-1", "rd-2"]
    pk["pool_autonomy"]["decide"] = {"kind": decide_kind, "short_measure": "effective_bets"}
    pk["pool_autonomy"]["act"]["receipts"] = [receipt] if receipt is not None else []
    pk["pool_autonomy"]["act"]["discovery"] = [
        {"demand_id": "rd-1", "matched": 0, "reason": None, "actions": []},
        {"demand_id": "rd-2", "matched": 0, "reason": None, "actions": []},
    ]
    return pk


def test_act_created_sibling_demand_correlated_inside_budget_without_weakening_trace():
    # Exact Codex R5 replay 4: Orient has rd-1 traced only; Act creates rd-2 and discovers both.
    pk = _act_created_packet(
        receipt={"route": "research:persona-demands", "demand_id": "rd-2", "created": True},
    )
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")}),
        _demand_record("rd-2", "p1", created_at="2026-12-25T10:10:32Z",
                       search_reason="template_search_unavailable:_RetrainFailure:registry timed out",
                       attempts={}),
    ])
    report = _run_with_details([pk], {"p1": detail}, now=HOSTED_NOW)
    assert report["verdict"] == "pending" and report["failed_personas"] == []
    assert stage(report, "p1", "search_attempted")["status"] == "passed"
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "pending" and reg["reason"] == "evaluation_rejected:real_backtest_validation"
    by_id = {d["demand_id"]: d for d in reg["values"]["open_demands"]}
    assert set(by_id) == {"rd-1", "rd-2"}
    assert by_id["rd-2"]["search_reason"] == "template_search_unavailable:registry_timeout"
    assert "rd-2" in probe.render(report) and "registry_timeout" in probe.render(report)

    # Negative controls: missing receipt / created=False / wrong decide / pre-existing / already in orient.
    for label, bad_pk, rd2_created, rd2_expires, rd2_attempts, expected_reason in (
        ("missing_receipt",
         _act_created_packet(receipt=None),
         "2026-12-25T10:10:32Z", "2027-01-07T10:00:00Z", {}, "unreadable:registration_identity_mismatch"),
        ("created_false",
         _act_created_packet(receipt={"route": "research:persona-demands", "demand_id": "rd-2", "created": False}),
         "2026-12-25T10:10:32Z", "2027-01-07T10:00:00Z", {}, "unreadable:registration_identity_mismatch"),
        ("decide_not_open_demand",
         _act_created_packet(decide_kind="no_action",
                             receipt={"route": "research:persona-demands", "demand_id": "rd-2", "created": True}),
         "2026-12-25T10:10:32Z", "2027-01-07T10:00:00Z", {}, "unreadable:registration_identity_mismatch"),
        ("pre_existing_created_at",
         _act_created_packet(receipt={"route": "research:persona-demands", "demand_id": "rd-2", "created": True}),
         "2026-12-21T08:00:00Z", "2027-01-07T10:00:00Z", {}, "unreadable:registration_identity_mismatch"),
        ("present_in_orient_without_trace",
         _act_created_packet(receipt={"route": "research:persona-demands", "demand_id": "rd-2", "created": True},
                             include_rd2_in_orient=True),
         "2026-12-25T10:10:32Z", "2027-01-07T10:00:00Z", {}, "unreadable:registration_identity_mismatch"),
        ("act_created_claims_untraced_approval",
         _act_created_packet(receipt={"route": "research:persona-demands", "demand_id": "rd-2", "created": True}),
         "2026-12-25T10:10:32Z", "2027-01-07T10:00:00Z",
         {"art-2": _fresh_attempt("art-2", "t:2", "rd-2", "p1", day="2026-12-25",
                                  status="admitted", registration={"status": "approved"})},
         "unreadable:registration_readback"),
        ("act_created_expired",
         _act_created_packet(receipt={"route": "research:persona-demands", "demand_id": "rd-2", "created": True}),
         "2026-12-25T10:10:32Z", "2026-12-25T11:00:00Z", {}, "stalled:secondary_demand:rd-2:expired"),
    ):
        bad_detail = _detail_body("p1", [
            _demand_record("rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                           attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")}),
            _demand_record("rd-2", "p1", created_at=rd2_created, expires_at=rd2_expires,
                           search_reason="template_search_unavailable:_RetrainFailure:registry timed out",
                           attempts=rd2_attempts),
        ])
        bad_report = _run_with_details([bad_pk], {"p1": bad_detail}, now=HOSTED_NOW)
        bad_reg = stage(bad_report, "p1", "registered")
        assert bad_report["verdict"] == "failed", (label, bad_reg)
        assert bad_reg["status"] == "failed" and bad_reg["reason"] == expected_reason, (label, bad_reg)


# ---------------------------------------------------------------------------
# Codex R6 independent review regressions (POOL-REFILL-OWNER-PROGRESS-20261227).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
@pytest.mark.parametrize("with_detail", [True, False])
def test_cross_demand_copied_approved_trace_fails_closed_both_orders(order, with_detail):
    # Exact Codex R6 #1: candidate_cycles() + active env-1 v7 + rd-2 with discovery
    # and rd-1's approved art-1 trace row copied into rd-2 (count stays 1).
    cycles, history = candidate_cycles()
    binding = {"runtime_id": "rt-1", "status": "active", "artifact_id": "env-1", "artifact_version": "v7",
               "capital_pool_id": "cp-1", "deployment_mode": "paper"}
    copied_cycles = json.loads(json.dumps(cycles))
    for pk in copied_cycles:
        pk["pool_autonomy"]["orient"]["open_demands"] = list(order)
        pk["pool_autonomy"]["act"]["discovery"].append(
            {"demand_id": "rd-2", "matched": 0, "reason": SEED, "actions": []}
        )
        approved_row = dict(pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-1"][0])
        pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-2"] = [approved_row]
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-01T08:00:00Z", attempts={
            "art-1": _fresh_attempt("art-1", "t:1", "rd-1", "p1", day="2026-12-04",
                                    status="admitted", registration={"status": "approved"}),
        }),
        _demand_record("rd-2", "p1", created_at="2026-12-01T08:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a2": _fresh_attempt("a2", "t:2", "rd-2", "p1", day="2026-12-03")}),
    ], snapshot_at="2026-12-09T12:00:00Z")
    if with_detail:
        report = _run_with_details(copied_cycles, {"p1": detail}, now=NOW,
                                   bindings=bindings_body([binding]), history=history)
    else:
        report = run(copied_cycles, history=history, bindings=bindings_body([binding]))
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"]
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == "unreadable:registration_identity_mismatch"
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(report, "p1", downstream)["status"] != "passed", (order, with_detail, downstream)

    # Positive control: removing the copied trace row from rd-2 lets rd-1 stay running while rd-2 is rejected/pending.
    clean_cycles = json.loads(json.dumps(cycles))
    for pk in clean_cycles:
        pk["pool_autonomy"]["orient"]["open_demands"] = list(order)
        pk["pool_autonomy"]["act"]["discovery"].append(
            {"demand_id": "rd-2", "matched": 0, "reason": SEED, "actions": []}
        )
        pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-2"] = []
    ok_detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-06T08:00:00Z", attempts={
            "art-1": _fresh_attempt("art-1", "t:1", "rd-1", "p1", day="2026-12-08",
                                    status="admitted", registration={"status": "approved"}),
        }),
        _demand_record("rd-2", "p1", created_at="2026-12-06T08:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a2": _fresh_attempt("a2", "t:2", "rd-2", "p1", day="2026-12-08")}),
    ], snapshot_at="2026-12-09T12:00:00Z")
    ok_report = _run_with_details(clean_cycles, {"p1": ok_detail}, now=NOW,
                                  bindings=bindings_body([binding]), history=history)
    assert ok_report["verdict"] == "pending" and ok_report["failed_personas"] == []
    assert stage(ok_report, "p1", "running")["status"] == "passed"
    by_id = {d["demand_id"]: d for d in stage(ok_report, "p1", "registered")["values"]["open_demands"]}
    assert by_id["rd-2"]["state"] == "active_evaluation"


def test_owner_vs_trace_cross_demand_attempt_conflict_fails_closed():
    # Trace claims art-1 on rd-2 only, while owner detail records art-1 under rd-1.
    cycles, history = candidate_cycles()
    binding = {"runtime_id": "rt-1", "status": "active", "artifact_id": "env-1", "artifact_version": "v7",
               "capital_pool_id": "cp-1", "deployment_mode": "paper"}
    for pk in cycles:
        pk["pool_autonomy"]["orient"]["open_demands"] = ["rd-1", "rd-2"]
        pk["pool_autonomy"]["act"]["discovery"].append(
            {"demand_id": "rd-2", "matched": 0, "reason": SEED, "actions": []}
        )
        approved_row = pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-1"].pop(0)
        pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-2"] = [approved_row]
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-04T08:00:00Z", attempts={
            "art-1": _fresh_attempt("art-1", "t:1", "rd-1", "p1", day="2026-12-04",
                                    status="admitted", registration={"status": "approved"}),
        }),
        _demand_record("rd-2", "p1", created_at="2026-12-04T08:00:00Z", attempts={}),
    ], snapshot_at="2026-12-09T12:00:00Z")
    report = _run_with_details(cycles, {"p1": detail}, now=NOW,
                               bindings=bindings_body([binding]), history=history)
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"]
    assert stage(report, "p1", "registered")["reason"] == "unreadable:registration_identity_mismatch"
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(report, "p1", downstream)["status"] != "passed", downstream


def _first_act_created_packet(*, publication=None, receipt=None, discovery=None):
    pk = packet("p1", "2026-12-25", demands=(), publication=publication,
                decide={"kind": "open_demand", "short_measure": "no_live_members"},
                discovery=discovery if discovery is not None else [
                    {"demand_id": "rd-1", "matched": 0, "reason": None, "actions": []}
                ],
                receipts=[receipt] if receipt is not None else [
                    {"route": "research:persona-demands", "demand_id": "rd-1", "created": True}
                ])
    return pk


def _run_counting_details(packets, details, *, now=HOSTED_NOW):
    calls = []

    def detail_fn(pid):
        calls.append(pid)
        return details[pid]

    report = probe.judge(
        body(packets), lambda pid: {"data": {"published": {}}},
        bindings_body([]), now, lambda did: {"decision_id": did, "status": "queued"},
        fetch_detail=detail_fn,
    )
    return report, calls


def test_first_act_created_demand_handles_dead_letter_exhaustion_and_pending():
    # Exact Codex R6 #2: orient.open_demands=[], decide open_demand, Act research:persona-demands
    # rd-1 created=True, discovery rd-1, owner created 2026-12-25T10:10:32Z.
    rd1_created = "2026-12-25T10:10:32Z"

    # 1. publication=DEAD + ordinary run_time_budget_exhausted -> 1 detail call, consultation failed.
    pk_dead = _first_act_created_packet(publication=DEAD)
    d_ord = _detail_body("p1", [_demand_record("rd-1", "p1", created_at=rd1_created,
                                               search_reason="run_time_budget_exhausted", attempts={})])
    r_dead, c_dead = _run_counting_details([pk_dead], {"p1": d_ord})
    assert c_dead == ["p1"]
    assert r_dead["verdict"] == "failed" and r_dead["failed_personas"] == ["p1"]
    assert stage(r_dead, "p1", "registered")["status"] == "pending"
    assert stage(r_dead, "p1", "registered")["values"]["owner_evidence"]["demand_id"] == "rd-1"
    cons = stage(r_dead, "p1", "consultation")
    assert cons["status"] == "failed" and "consultation_dead_lettered" in cons["reason"]

    # 2. Unchanged publication + empty search_completed -> 1 detail call, exhausted failed.
    pk_ok = _first_act_created_packet()
    d_exh = _detail_body("p1", [_demand_record("rd-1", "p1", created_at=rd1_created,
                                               search_reason="search_completed", attempts={}, excluded_by_reason={})])
    r_exh, c_exh = _run_counting_details([pk_ok], {"p1": d_exh})
    assert c_exh == ["p1"]
    assert r_exh["verdict"] == "failed" and r_exh["failed_personas"] == ["p1"]
    assert stage(r_exh, "p1", "registered")["reason"] == "stalled:template_search_exhausted"

    # 3. Ordinary new demand (and with 1 fresh rejection) -> 1 detail call, pending.
    r_pend, c_pend = _run_counting_details([pk_ok], {"p1": d_ord})
    assert c_pend == ["p1"]
    assert r_pend["verdict"] == "pending" and r_pend["failed_personas"] == []
    assert stage(r_pend, "p1", "demand_open")["status"] == "pending"
    assert stage(r_pend, "p1", "demand_open")["reason"] == "demand_opened_this_cycle"

    d_rej = _detail_body("p1", [_demand_record(
        "rd-1", "p1", created_at=rd1_created, search_reason="run_time_budget_exhausted",
        attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")},
    )])
    r_rej, c_rej = _run_counting_details([pk_ok], {"p1": d_rej})
    assert c_rej == ["p1"]
    assert r_rej["verdict"] == "pending"
    assert stage(r_rej, "p1", "registered")["reason"] == "evaluation_rejected:real_backtest_validation"

    # 4. Negative controls: pre-existing created_at, untraced approval, expired, missing.
    for label, detail, expected in (
        ("pre_existing", _detail_body("p1", [_demand_record("rd-1", "p1", created_at="2026-12-21T08:00:00Z")]),
         "unreadable:registration_identity_mismatch"),
        ("untraced_approval", _detail_body("p1", [_demand_record(
            "rd-1", "p1", created_at=rd1_created,
            attempts={"art-1": _fresh_attempt("art-1", "t:1", "rd-1", "p1", day="2026-12-25",
                                              status="admitted", registration={"status": "approved"})},
        )]), "unreadable:registration_readback"),
        ("expired", _detail_body("p1", [_demand_record(
            "rd-1", "p1", created_at=rd1_created, expires_at="2026-12-25T11:00:00Z",
        )]), "stalled:demand_expired"),
        ("missing", _detail_body("p1", []), "unreadable:open_demand_missing"),
    ):
        r_bad, c_bad = _run_counting_details([pk_ok], {"p1": detail})
        assert c_bad == ["p1"], label
        assert r_bad["verdict"] == "failed", (label, r_bad)
        assert stage(r_bad, "p1", "registered")["reason"] == expected, (label, stage(r_bad, "p1", "registered"))

    # 5. publication=DEAD with decide open_demand and no created receipt still fails consultation.
    pk_no_rcpt = packet("p1", "2026-12-25", demands=(), publication=DEAD,
                        decide={"kind": "open_demand", "short_measure": "no_live_members"},
                        discovery=[], receipts=[])
    r_nr, _ = _run_counting_details([pk_no_rcpt], {"p1": d_ord})
    assert r_nr["verdict"] == "failed"
    assert stage(r_nr, "p1", "consultation")["status"] == "failed"
    assert "consultation_dead_lettered" in stage(r_nr, "p1", "consultation")["reason"]


@pytest.mark.parametrize("demands", [("rd-1",), ("rd-1", "rd-2"), ("rd-2", "rd-1")])
def test_single_traced_packet_empty_discovery_verifies_owner_no_search_age(demands):
    # Exact Codex R6 #3: single Dec 25 _traced_packet with act.discovery=[], 1 or 2 owner
    # demands created Dec 22 09Z has_search=False -> 1 bounded GET, stalled:no_search_attempt 3>2.
    pk = _traced_packet("p1", "2026-12-25", demands=demands)
    pk["pool_autonomy"]["act"]["discovery"] = []
    over_detail = _detail_body("p1", [
        _demand_record(did, "p1", created_at="2026-12-22T09:00:00Z", has_search=False)
        for did in demands
    ])
    r_over, c_over = _run_counting_details([pk], {"p1": over_detail})
    assert c_over == ["p1"]
    assert r_over["verdict"] == "failed" and r_over["failed_personas"] == ["p1"]
    s_over = stage(r_over, "p1", "search_attempted")
    assert s_over["status"] == "failed" and s_over["reason"] == "stalled:no_search_attempt"
    assert s_over["values"]["weekday_cycles"] == 3 and s_over["values"]["budget"] == 2

    # Within-budget control: created Dec 23 09Z -> 2 weekday cycles <= 2, stays pending with true age.
    ok_detail = _detail_body("p1", [
        _demand_record(did, "p1", created_at="2026-12-23T09:00:00Z", has_search=False)
        for did in demands
    ])
    r_ok, c_ok = _run_counting_details([pk], {"p1": ok_detail})
    assert c_ok == ["p1"]
    assert r_ok["verdict"] == "pending" and r_ok["failed_personas"] == []
    s_ok = stage(r_ok, "p1", "search_attempted")
    assert s_ok["status"] == "pending" and s_ok["reason"] == "no_search_attempt_yet"
    assert s_ok["values"]["age_weekday_cycles"] == 2
    assert s_ok["values"]["weekday_cycles"] == 2 and s_ok["values"]["budget"] == 2


def test_single_traced_packet_empty_discovery_bounded_check_transport():
    # Exercises probe.check to confirm exactly one GET /bff/personas/{pid} is issued.
    pk = _traced_packet("p1", "2026-12-25", demands=("rd-1",))
    pk["pool_autonomy"]["act"]["discovery"] = []
    app_packets, app_history = candidate_cycles("p-ok")
    detail_paths = []
    responses = {
        probe.PACKETS: body([pk] + app_packets),
        probe.BINDINGS: bindings_body([]),
        probe.PUBLISH_HISTORY.format(persona_id="p1"): {"data": {"published": {}}},
        probe.PUBLISH_HISTORY.format(persona_id="p-ok"): app_history,
        probe.PERSONA_DETAIL.format(persona_id="p1"): _detail_body("p1", [
            _demand_record("rd-1", "p1", created_at="2026-12-22T09:00:00Z", has_search=False),
        ]),
    }

    def fetch(path):
        if path.startswith("/bff/personas/") and "publish-history" not in path:
            detail_paths.append(path)
        return responses[path]

    report = probe.check(fetch, HOSTED_NOW)
    assert detail_paths == ["/bff/personas/p1"]
    assert stage(report, "p1", "search_attempted")["reason"] == "stalled:no_search_attempt"
    assert stage(report, "p1", "search_attempted")["values"]["weekday_cycles"] == 3


@pytest.mark.parametrize("case,attempt,ts_paper_only", [
    ("non_numerical_registry_timeout",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25",
                    checks={"registry_timeout": False}, failed_checks=("registry_timeout",)),
     None),
    ("mixed_unknown_check_name",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25",
                    checks={"oos_sharpe_positive_after_costs": False, "registry_timeout": False},
                    failed_checks=("oos_sharpe_positive_after_costs", "registry_timeout")),
     None),
    ("omitted_false_check_in_failed_checks",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25",
                    checks={"oos_sharpe_positive_after_costs": False, "oos_minimum_round_trips_met": False},
                    failed_checks=("oos_sharpe_positive_after_costs",)),
     None),
    ("duplicate_failed_check_entry",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25",
                    checks={"oos_sharpe_positive_after_costs": False},
                    failed_checks=("oos_sharpe_positive_after_costs", "oos_sharpe_positive_after_costs")),
     None),
    ("template_search_paper_only_false",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25"),
     False),
    ("gate_passed_true_contradiction",
     None,  # built below
     None),
    ("gate_metadata_paper_only_false",
     _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25", gate_metadata={"paper_only": False}),
     None),
])
def test_non_numerical_checks_and_contradictory_paper_or_passed_rejected(case, attempt, ts_paper_only):
    # Exact Codex R6 #4: reject non-gate.py check names, incomplete failed_checks,
    # explicit template_search.paper_only=False, gate.passed=True, and gate.metadata.paper_only=False.
    if case == "gate_passed_true_contradiction":
        attempt = _fresh_attempt("a1", "t:1", "rd-1", day="2026-12-25")
        attempt["gate"]["passed"] = True
    packets = [_traced_packet("p1", d) for d in ("2026-12-21", "2026-12-25")]
    demand = _demand_record("rd-1", "p1", attempts={"a1": attempt})
    if ts_paper_only is not None:
        demand["discovery"]["template_search"]["paper_only"] = ts_paper_only
    report = _run_with_details(packets, {"p1": _detail_body("p1", [demand])}, now=HOSTED_NOW)
    reg = stage(report, "p1", "registered")
    assert report["verdict"] == "failed", (case, reg)
    assert reg["status"] == "failed" and reg["reason"] == "stalled:search_only", (case, reg)
    ev = reg["values"]["owner_evidence"]
    assert ev["fresh_total"] == 0 and ev["unverified_attempts"] == 1, (case, ev)


def test_full_gate_py_numerical_checks_and_legacy_row_accepted():
    packets = [_traced_packet("p1", d) for d in ("2026-12-21", "2026-12-25")]
    full_checks = {
        "sharpe_values_finite": True,
        "oos_sharpe_positive_after_costs": False,
        "oos_sharpe_exceeds_deflated_threshold": False,
        "oos_sharpe_beats_buy_and_hold": False,
        "oos_max_drawdown_within_mandate": True,
        "oos_minimum_round_trips_met": True,
        "walk_forward_consistent_across_folds": False,
    }
    full_failed = [k for k, v in full_checks.items() if not v]
    att_full = _fresh_attempt(
        "a-full", "t:full", "rd-1", day="2026-12-25",
        checks=full_checks, failed_checks=full_failed,
        gate_metadata={"paper_only": True, "passed_all_required": False, "source_task_id": "rd-1"},
    )
    att_full["gate"]["passed"] = False
    d_full = _demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted", attempts={"a-full": att_full})
    d_full["discovery"]["template_search"]["paper_only"] = True
    r_full = _run_with_details(packets, {"p1": _detail_body("p1", [d_full])}, now=HOSTED_NOW)
    assert r_full["verdict"] == "pending" and r_full["failed_personas"] == []
    ev_full = stage(r_full, "p1", "registered")["values"]["owner_evidence"]
    assert ev_full["fresh_total"] == 1 and ev_full["unverified_attempts"] == 0

    # Genuine legacy row omitting template_search.paper_only, gate.passed, attempt_day, metadata, replication_status.
    att_leg = _fresh_attempt("a-leg", "t:leg", "rd-1", day="2026-12-25",
                             include_attempt_day=False, replication_status=False)
    d_leg = _demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted", attempts={"a-leg": att_leg})
    assert "paper_only" not in d_leg["discovery"]["template_search"]
    assert "passed" not in att_leg["gate"]
    r_leg = _run_with_details(packets, {"p1": _detail_body("p1", [d_leg])}, now=HOSTED_NOW)
    assert r_leg["verdict"] == "pending" and r_leg["failed_personas"] == []
    ev_leg = stage(r_leg, "p1", "registered")["values"]["owner_evidence"]
    assert ev_leg["fresh_total"] == 1 and ev_leg["legacy_undated_attempt_day"] == 1


# ---------------------------------------------------------------------------
# Codex R7 independent review regressions (POOL-REFILL-OWNER-PROGRESS-20261227).
# ---------------------------------------------------------------------------

def _r7_dual_approved_cycles(order):
    cycles, history = candidate_cycles()
    binding = {"runtime_id": "rt-1", "status": "active", "artifact_id": "env-1", "artifact_version": "v7",
               "capital_pool_id": "cp-1", "deployment_mode": "paper"}
    for pk in cycles:
        pk["pool_autonomy"]["orient"]["open_demands"] = list(order)
        pk["pool_autonomy"]["orient"]["candidate_count"] = 2
        pk["pool_autonomy"]["act"]["discovery"].append(
            {"demand_id": "rd-2", "matched": 0, "reason": SEED, "actions": []}
        )
        pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-2"] = [
            {"status": "approved", "attempt_id": "art-2", "registry_id": "art-2", "candidate_ref": "art-2",
             "approval_decision_id": "apv-2", "baseline_ref": "apv-2"}
        ]
    return cycles, history, binding


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
@pytest.mark.parametrize("case,mutate,expected_reason,secret", [
    ("attempt_demand_ref_conflict",
     lambda att: att.__setitem__("demand_ref", "rd-2"),
     "unreadable:registration_identity_mismatch", None),
    ("attempt_paper_only_false",
     lambda att: att.__setitem__("paper_only", False),
     "unreadable:registration_identity_mismatch", None),
    ("registration_foreign_tenant",
     lambda att: att["registration"].__setitem__("tenant_id", "foreign-secret-t"),
     "unreadable:open_demands_attempt_scope_mismatch", "foreign-secret-t"),
    ("registration_foreign_persona",
     lambda att: att["registration"].__setitem__("persona_id", "foreign-secret-p"),
     "unreadable:open_demands_attempt_scope_mismatch", "foreign-secret-p"),
    ("registration_approval_and_baseline_conflict",
     lambda att: att["registration"].update(approval_decision_id="apv-2", baseline_ref="apv-2"),
     "unreadable:registration_identity_mismatch", None),
    ("registration_baseline_ref_conflict",
     lambda att: att["registration"].__setitem__("baseline_ref", "apv-2"),
     "unreadable:registration_identity_mismatch", None),
    ("registration_registry_id_conflict",
     lambda att: att["registration"].__setitem__("registry_id", "art-2"),
     "unreadable:registration_identity_mismatch", None),
    ("registration_paper_only_false",
     lambda att: att["registration"].__setitem__("paper_only", False),
     "unreadable:registration_identity_mismatch", None),
])
def test_traced_owner_identity_conflicts_fail_closed_both_orders(order, case, mutate, expected_reason, secret):
    cycles, history, binding = _r7_dual_approved_cycles(order)
    art1 = _fresh_attempt("art-1", "t:1", "rd-1", "p1", day="2026-12-04",
                          status="admitted", registration={"status": "approved"})
    mutate(art1)
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-01T08:00:00Z", attempts={"art-1": art1}),
        _demand_record("rd-2", "p1", created_at="2026-12-01T08:00:00Z", attempts={}),
    ], snapshot_at="2026-12-09T12:00:00Z")
    report = _run_with_details(cycles, {"p1": detail}, now=NOW,
                               bindings=bindings_body([binding]), history=history)
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"], (order, case, report)
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == expected_reason, (order, case, reg)
    assert reg["values"].get("visible_refs", []) == [], (order, case, reg)
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(report, "p1", downstream)["status"] != "passed", (order, case, downstream)
    if secret:
        assert secret not in json.dumps(report)
        assert secret not in probe.render(report)


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
@pytest.mark.parametrize("reg_payload", [
    {"status": "approved"},
    {
        "status": "approved",
        "tenant_id": "t1",
        "persona_id": "p1",
        "demand_ref": "rd-1",
        "paper_only": True,
        "registry_id": "art-1",
        "source_strategy_spec_id": "art-1",
        "approval_decision_id": "apv-1",
        "baseline_ref": "apv-1",
    },
])
def test_traced_owner_matching_controls_pass_both_orders(order, reg_payload):
    cycles, history, binding = _r7_dual_approved_cycles(order)
    art1 = _fresh_attempt("art-1", "t:1", "rd-1", "p1", day="2026-12-04",
                          status="admitted", registration=dict(reg_payload))
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-01T08:00:00Z", attempts={"art-1": art1}),
        _demand_record("rd-2", "p1", created_at="2026-12-01T08:00:00Z", attempts={}),
    ], snapshot_at="2026-12-09T12:00:00Z")
    report = _run_with_details(cycles, {"p1": detail}, now=NOW,
                               bindings=bindings_body([binding]), history=history)
    assert report["verdict"] == "passed" and report["failed_personas"] == [], (order, report)
    assert [s["status"] for s in report["personas"][0]["stages"]] == ["passed"] * 9


@pytest.mark.parametrize("case,extra,expected_reason,secret", [
    ("rejected_with_approved_registration",
     {"registration": {"status": "approved"}},
     "unreadable:registration_identity_mismatch", None),
    ("rejected_with_registration_error",
     {"registration_error": "TimeoutError:reg"},
     "unreadable:registration_identity_mismatch", None),
    ("rejected_with_foreign_registration_tenant",
     {"registration": {"status": "approved", "tenant_id": "foreign-reg-t"}},
     "unreadable:open_demands_attempt_scope_mismatch", "foreign-reg-t"),
])
def test_rejected_attempt_with_contradictory_registration_never_counts_as_progress(
    case, extra, expected_reason, secret,
):
    packets = [_traced_packet("p1", d) for d in ("2026-12-21", "2026-12-25")]
    att = _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25", **extra)
    detail = _detail_body("p1", [_demand_record(
        "rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
        attempts={"a1": att},
    )])
    report = _run_with_details(packets, {"p1": detail}, now=HOSTED_NOW)
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"], (case, report)
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == expected_reason, (case, reg)
    assert "owner_evidence" not in reg["values"], (case, reg)
    assert report["personas"][0]["operational_status"]["demand_progress"] == "unreadable"
    if secret:
        assert secret not in json.dumps(report)
        assert secret not in probe.render(report)

    # Positive control: clean rejected attempt stays pending with fresh_total=1.
    clean_att = _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")
    clean_detail = _detail_body("p1", [_demand_record(
        "rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
        attempts={"a1": clean_att},
    )])
    clean_report = _run_with_details(packets, {"p1": clean_detail}, now=HOSTED_NOW)
    assert clean_report["verdict"] == "pending"
    assert stage(clean_report, "p1", "registered")["values"]["owner_evidence"]["fresh_total"] == 1


@pytest.mark.parametrize("rd1_trace_row", [
    {"attempt_id": "art-1", "status": "registration_failed"},
    {"attempt_id": "art-1", "status": "missing_readback"},
    {"attempt_id": "art-1", "status": "registration_refused"},
    {"attempt_id": "art-1", "status": "approved", "registry_id": "art-1",
     "approval_decision_id": "apv-1", "baseline_ref": "apv-1", "candidate_ref": None},
])
def test_act_created_sibling_triggers_bounded_get_across_non_search_orient_states(rd1_trace_row):
    pk = _act_created_packet(
        receipt={"route": "research:persona-demands", "demand_id": "rd-2", "created": True},
    )
    pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-1"] = [dict(rd1_trace_row)]
    rd1_rec = _demand_record("rd-1", "p1", created_at="2026-12-24T08:00:00Z", attempts={})

    for label, rd2_rows, expected_verdict, expected_reason in (
        ("exhausted",
         [_demand_record("rd-2", "p1", created_at="2026-12-25T10:10:32Z",
                         search_reason="search_completed", attempts={}, excluded_by_reason={})],
         "failed", "stalled:secondary_demand:rd-2:exhausted"),
        ("expired",
         [_demand_record("rd-2", "p1", created_at="2026-12-25T10:10:32Z",
                         expires_at="2026-12-25T11:00:00Z", attempts={})],
         "failed", "stalled:secondary_demand:rd-2:expired"),
        ("missing",
         [],
         "failed", "unreadable:open_demand_missing"),
        ("ordinary_new",
         [_demand_record("rd-2", "p1", created_at="2026-12-25T10:10:32Z",
                         search_reason="run_time_budget_exhausted", attempts={})],
         "pending", None),
    ):
        report, calls = _run_counting_details([pk], {"p1": _detail_body("p1", [rd1_rec] + rd2_rows)})
        assert calls == ["p1"], (rd1_trace_row["status"], label, calls)
        assert report["verdict"] == expected_verdict, (rd1_trace_row["status"], label, report)
        if expected_reason is not None:
            reg = stage(report, "p1", "registered")
            assert reg["status"] == "failed" and reg["reason"] == expected_reason, (
                rd1_trace_row["status"], label, reg,
            )


def test_act_created_sibling_absent_from_detail_fails_even_with_active_primary_rejection():
    pk = _act_created_packet(
        receipt={"route": "research:persona-demands", "demand_id": "rd-2", "created": True},
    )
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-24T08:00:00Z",
                       search_reason="run_time_budget_exhausted",
                       attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")}),
    ])
    report, calls = _run_counting_details([pk], {"p1": detail})
    assert calls == ["p1"]
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"]
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == "unreadable:open_demand_missing"
    by_id = {d["demand_id"]: d for d in reg["values"]["open_demands"]}
    assert set(by_id) == {"rd-1", "rd-2"}
    assert by_id["rd-2"]["state"] == "open_demand_missing"

    # Bounded probe.check transport: 1 GET for p1 with Act-created sibling, 0 for registered p-ok.
    pk_reg = _act_created_packet(
        receipt={"route": "research:persona-demands", "demand_id": "rd-2", "created": True},
    )
    pk_reg["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-1"] = [
        {"attempt_id": "art-1", "status": "registration_failed"},
    ]
    app_packets, app_history = candidate_cycles("p-ok")
    detail_paths = []
    responses = {
        probe.PACKETS: body([pk_reg] + app_packets),
        probe.BINDINGS: bindings_body([{
            "runtime_id": "rt-1", "status": "active", "artifact_id": "env-1",
            "artifact_version": "v7", "capital_pool_id": "cp-1", "deployment_mode": "paper",
        }]),
        probe.PUBLISH_HISTORY.format(persona_id="p1"): {"data": {"published": {}}},
        probe.PUBLISH_HISTORY.format(persona_id="p-ok"): app_history,
        probe.PERSONA_DETAIL.format(persona_id="p1"): _detail_body("p1", [
            _demand_record("rd-1", "p1", created_at="2026-12-24T08:00:00Z", attempts={}),
            _demand_record("rd-2", "p1", created_at="2026-12-25T10:10:32Z",
                           search_reason="search_completed", attempts={}, excluded_by_reason={}),
        ]),
    }

    def fetch(path):
        if path.startswith("/bff/personas/") and "publish-history" not in path:
            detail_paths.append(path)
        return responses[path]

    checked = probe.check(fetch, HOSTED_NOW)
    assert detail_paths == ["/bff/personas/p1"]
    assert checked["verdict"] == "failed" and checked["failed_personas"] == ["p1"]
    assert stage(checked, "p1", "registered")["reason"] == "stalled:secondary_demand:rd-2:exhausted"


# ---------------------------------------------------------------------------
# Codex R8 independent review regressions (POOL-REFILL-OWNER-PROGRESS-20261227).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
def test_r8_untraced_owner_registration_claims_and_expiry_enforced_both_orders(order):
    # Control passes all 9 stages.
    cycles, history, binding = _r7_dual_approved_cycles(order)
    art1 = _fresh_attempt("art-1", "t:1", "rd-1", "p1", day="2026-12-04",
                          status="admitted", registration={"status": "approved"})
    rd2_rec = _demand_record("rd-2", "p1", created_at="2026-12-01T08:00:00Z", attempts={})

    def _run_case(pkts, rd1_attempts, *, rd1_expires="2027-01-07T10:00:00Z"):
        detail = _detail_body("p1", [
            _demand_record("rd-1", "p1", created_at="2026-12-01T08:00:00Z",
                           expires_at=rd1_expires, attempts=rd1_attempts),
            rd2_rec,
        ], snapshot_at="2026-12-09T12:00:00Z")
        return _run_with_details(pkts, {"p1": detail}, now=NOW,
                                 bindings=bindings_body([binding]), history=history)

    ctrl = _run_case(cycles, {"art-1": art1})
    assert ctrl["verdict"] == "passed" and ctrl["failed_personas"] == []
    assert [s["status"] for s in ctrl["personas"][0]["stages"]] == ["passed"] * 9

    # Untraced approved art-3 Dec 5 fails unreadable:registration_readback even if gate is removed,
    # gate_run_id is copied from art-1, or template_id is copied from art-1.
    for variant in ("distinct", "no_gate", "copied_gate_run_id", "copied_template_id"):
        art3 = _fresh_attempt("art-3", "t:3", "rd-1", "p1", day="2026-12-05",
                              status="admitted", registration={"status": "approved"})
        if variant == "no_gate":
            art3.pop("gate")
        elif variant == "copied_gate_run_id":
            art3["gate"]["gate_run_id"] = art1["gate"]["gate_run_id"]
        elif variant == "copied_template_id":
            art3["template_id"] = art1["template_id"]
        rep = _run_case(cycles, {"art-1": art1, "art-3": art3})
        assert rep["verdict"] == "failed" and rep["failed_personas"] == ["p1"], (order, variant, rep)
        reg = stage(rep, "p1", "registered")
        assert reg["status"] == "failed" and reg["reason"] == "unreadable:registration_readback", (
            order, variant, reg,
        )
        for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
            assert stage(rep, "p1", downstream)["status"] == "passed", (order, variant, downstream)

    # Untraced admitted art-3 Dec 1 with TimeoutError:registry and no registration (normal and without gate)
    # fails overdue missing registration while keeping independent running proof.
    expected_unreg = (
        "stalled:admitted_without_registration"
        if order[0] == "rd-1"
        else "stalled:secondary_demand:rd-1:admitted_unregistered"
    )
    for variant in ("with_gate", "no_gate"):
        art3 = _fresh_attempt("art-3", "t:3", "rd-1", "p1", day="2026-12-01",
                              status="admitted", registration_error="TimeoutError:registry")
        if variant == "no_gate":
            art3.pop("gate")
        rep = _run_case(cycles, {"art-1": art1, "art-3": art3})
        assert rep["verdict"] == "failed" and rep["failed_personas"] == ["p1"], (order, variant, rep)
        reg = stage(rep, "p1", "registered")
        assert reg["status"] == "failed" and reg["reason"] == expected_unreg, (order, variant, reg)
        assert reg["values"]["weekday_cycles"] == 5 and reg["values"]["budget"] == 3
        by_id = {d["demand_id"]: d for d in reg["values"]["open_demands"]}
        assert by_id["rd-1"]["admitted_unregistered"] == 1
        for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
            assert stage(rep, "p1", downstream)["status"] == "passed", (order, variant, downstream)

    # Control alone with rd-1 expired (2026-12-09T10:00:00Z < NOW Dec 9 12Z) fails expiry while keeping running proof.
    expected_exp = (
        "stalled:demand_expired"
        if order[0] == "rd-1"
        else "stalled:secondary_demand:rd-1:expired"
    )
    exp_rep = _run_case(cycles, {"art-1": art1}, rd1_expires="2026-12-09T10:00:00Z")
    assert exp_rep["verdict"] == "failed" and exp_rep["failed_personas"] == ["p1"], (order, exp_rep)
    exp_reg = stage(exp_rep, "p1", "registered")
    assert exp_reg["status"] == "failed" and exp_reg["reason"] == expected_exp, (order, exp_reg)
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(exp_rep, "p1", downstream)["status"] == "passed", (order, downstream)

    # Legitimate traced refusal control passes all 9 stages.
    ref_cycles = json.loads(json.dumps(cycles))
    for pk in ref_cycles:
        pk["pool_autonomy"]["orient"]["registration_trace"]["demands"]["rd-1"].append(
            {"attempt_id": "art-ref", "status": "registration_refused"}
        )
    art_ref_ok = _fresh_attempt(
        "art-ref", "t:ref", "rd-1", "p1", day="2026-12-01", status="admitted",
        registration_error="CandidateRegistrationError:governance_approval_not_decided_approved:not_approved",
    )
    ref_ok = _run_case(ref_cycles, {"art-1": art1, "art-ref": art_ref_ok})
    assert ref_ok["verdict"] == "passed" and ref_ok["failed_personas"] == [], (order, ref_ok)
    assert [s["status"] for s in ref_ok["personas"][0]["stages"]] == ["passed"] * 9

    # Contradictory traced refusal with TimeoutError:registry fails closed and clears downstream passes.
    art_ref_bad = _fresh_attempt(
        "art-ref", "t:ref", "rd-1", "p1", day="2026-12-01", status="admitted",
        registration_error="TimeoutError:registry",
    )
    ref_bad = _run_case(ref_cycles, {"art-1": art1, "art-ref": art_ref_bad})
    assert ref_bad["verdict"] == "failed" and ref_bad["failed_personas"] == ["p1"], (order, ref_bad)
    assert stage(ref_bad, "p1", "registered")["reason"] == "unreadable:registration_identity_mismatch"
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(ref_bad, "p1", downstream)["status"] != "passed", (order, downstream)


@pytest.mark.parametrize("case,ts_value", [
    ("absent", None),
    ("empty_dict", {}),
    ("empty_attempts_only", {"attempts": {}}),
    ("future_run_at_empty_attempts", {"run_at": "2026-12-28T10:20:00Z", "attempts": {}}),
    ("future_run_at_with_reason", {"run_at": "2026-12-28T10:20:00Z",
                                   "reason": "run_time_budget_exhausted", "attempts": {}}),
    ("in_window_run_at_without_reason_or_attempts", {"run_at": "2026-12-25T10:20:00Z", "attempts": {}}),
    ("paper_only_false", {"paper_only": False, "run_at": "2026-12-25T10:20:00Z",
                          "reason": "run_time_budget_exhausted", "attempts": {}}),
])
def test_r8_empty_or_future_template_search_never_lifts_no_search_attempt(case, ts_value):
    pk = _traced_packet("p1", "2026-12-25", demands=("rd-1",))
    pk["pool_autonomy"]["act"]["discovery"] = []
    rec = _demand_record("rd-1", "p1", created_at="2026-12-22T09:00:00Z", has_search=False)
    if ts_value is not None:
        rec["discovery"] = {"template_search": ts_value}
    report = _run_with_details([pk], {"p1": _detail_body("p1", [rec])}, now=HOSTED_NOW)
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"], (case, report)
    st = stage(report, "p1", "search_attempted")
    assert st["status"] == "failed" and st["reason"] == "stalled:no_search_attempt", (case, st)
    assert st["values"]["weekday_cycles"] == 3 and st["values"]["budget"] == 2, (case, st)


def test_r8_valid_scoped_owner_search_and_within_budget_controls():
    pk = _traced_packet("p1", "2026-12-25", demands=("rd-1",))
    pk["pool_autonomy"]["act"]["discovery"] = []

    # Valid in-window run_at + reason + Dec 25 rejected fresh attempt lifts no_search_attempt.
    rec_att = _demand_record("rd-1", "p1", created_at="2026-12-22T09:00:00Z",
                             search_reason="run_time_budget_exhausted",
                             attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")})
    r_att = _run_with_details([pk], {"p1": _detail_body("p1", [rec_att])}, now=HOSTED_NOW)
    assert r_att["verdict"] == "pending" and r_att["failed_personas"] == []
    assert stage(r_att, "p1", "search_attempted")["status"] == "passed"
    assert stage(r_att, "p1", "registered")["reason"] == "evaluation_rejected:real_backtest_validation"

    # Valid in-window run_at + typed registry timeout reason with empty attempts (age 3 <= 3) stays pending.
    rec_to = _demand_record("rd-1", "p1", created_at="2026-12-22T09:00:00Z",
                            search_reason="template_search_unavailable:_RetrainFailure:registry timed out",
                            attempts={})
    r_to = _run_with_details([pk], {"p1": _detail_body("p1", [rec_to])}, now=HOSTED_NOW)
    assert r_to["verdict"] == "pending" and r_to["failed_personas"] == []
    assert stage(r_to, "p1", "search_attempted")["status"] == "passed"
    assert stage(r_to, "p1", "registered")["reason"] == "template_search_unavailable:registry_timeout"

    # Within 2-cycle budget (created Dec 23 -> age 2 <= 2) with empty template_search stays pending.
    rec_new = _demand_record("rd-1", "p1", created_at="2026-12-23T09:00:00Z", has_search=False)
    rec_new["discovery"] = {"template_search": {}}
    r_new = _run_with_details([pk], {"p1": _detail_body("p1", [rec_new])}, now=HOSTED_NOW)
    assert r_new["verdict"] == "pending" and r_new["failed_personas"] == []
    s_new = stage(r_new, "p1", "search_attempted")
    assert s_new["status"] == "pending" and s_new["reason"] == "no_search_attempt_yet"
    assert s_new["values"]["weekday_cycles"] == 2 and s_new["values"]["budget"] == 2


@pytest.mark.parametrize("second_criterion", [
    {"criterion_id": "real_backtest_validation", "passed": True,
     "details": {"status": "passed", "backtest_run_id": "bt-a"}},
    {"criterion_id": "schema_validity", "passed": True, "details": {}},
])
@pytest.mark.parametrize("reversed_order", [False, True])
def test_r8_conflicting_duplicate_gate_criteria_rejected_order_independently(second_criterion, reversed_order):
    packets = [_traced_packet("p1", d) for d in ("2026-12-21", "2026-12-25")]
    att = _fresh_attempt("a", "t:a", "rd-1", "p1", day="2026-12-25", backtest_run_id="bt-a")
    results = list(att["gate"]["results"])
    if second_criterion["criterion_id"] == "schema_validity":
        # Add both conflicting schema_validity entries alongside the real_backtest_validation entry.
        results.append({"criterion_id": "schema_validity", "passed": False, "details": {}})
    results.append(dict(second_criterion))
    if reversed_order:
        results.reverse()
    att["gate"]["results"] = results
    detail = _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                attempts={"a": att})])
    report = _run_with_details(packets, {"p1": detail}, now=HOSTED_NOW)
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"], report
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == "stalled:search_only", reg
    ev = reg["values"]["owner_evidence"]
    assert ev["fresh_total"] == 0 and ev["unverified_attempts"] == 1, ev


@pytest.mark.parametrize("reversed_order", [False, True])
def test_r8_distinct_passing_criterion_alongside_rbv_rejection_accepted(reversed_order):
    packets = [_traced_packet("p1", d) for d in ("2026-12-21", "2026-12-25")]
    att = _fresh_attempt("a", "t:a", "rd-1", "p1", day="2026-12-25", backtest_run_id="bt-a")
    results = list(att["gate"]["results"]) + [{"criterion_id": "schema_validity", "passed": True, "details": {}}]
    if reversed_order:
        results.reverse()
    att["gate"]["results"] = results
    detail = _detail_body("p1", [_demand_record("rd-1", "p1", search_reason="run_time_budget_exhausted",
                                                attempts={"a": att})])
    report = _run_with_details(packets, {"p1": detail}, now=HOSTED_NOW)
    assert report["verdict"] == "pending" and report["failed_personas"] == []
    ev = stage(report, "p1", "registered")["values"]["owner_evidence"]
    assert ev["fresh_total"] == 1 and ev["unverified_attempts"] == 0


# ---------------------------------------------------------------------------
# Codex R9 independent review regressions (POOL-REFILL-OWNER-PROGRESS-20261227).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
@pytest.mark.parametrize("case,mutate", [
    ("rbv_passed_false_failed_status",
     lambda g: g["results"][0].update(
         passed=False,
         details={
             "status": "failed",
             "backtest_run_id": "bt-art-1",
             "checks": {"oos_sharpe_positive_after_costs": False},
             "failed_checks": ["oos_sharpe_positive_after_costs"],
         },
     )),
    ("duplicate_pass_then_fail_rbv",
     lambda g: g["results"].append({
         "criterion_id": "real_backtest_validation",
         "passed": False,
         "details": {"status": "failed", "backtest_run_id": "bt-art-1"},
     })),
    ("duplicate_fail_then_pass_rbv",
     lambda g: g["results"].insert(0, {
         "criterion_id": "real_backtest_validation",
         "passed": False,
         "details": {"status": "failed", "backtest_run_id": "bt-art-1"},
     })),
    ("rbv_passed_true_but_details_failed",
     lambda g: g["results"][0]["details"].update(status="failed")),
    ("rbv_passed_true_with_non_empty_failed_checks",
     lambda g: g["results"][0]["details"].update(failed_checks=["oos_sharpe_positive_after_costs"])),
    ("rbv_passed_true_with_false_check",
     lambda g: g["results"][0]["details"].update(checks={"oos_sharpe_positive_after_costs": False})),
    ("required_schema_validity_false",
     lambda g: g["results"].append({"criterion_id": "schema_validity", "passed": False, "details": {}})),
    ("schema_cannot_be_downgraded",
     lambda g: g["results"].append({"criterion_id": "schema_validity", "passed": False, "required": False})),
    ("backtest_cannot_be_downgraded",
     lambda g: g["results"][0].update(passed=False, required=False, details={})),
    ("required_mechanism_stage_false",
     lambda g: g["results"].append({"criterion_id": "mechanism_stage", "passed": False, "details": {}})),
])
def test_r9_traced_admitted_gate_result_conflicts_fail_closed_both_orders(order, case, mutate):
    cycles, history, binding = _r7_dual_approved_cycles(order)
    art1 = _fresh_attempt("art-1", "t:1", "rd-1", "p1", day="2026-12-04",
                          status="admitted", registration={"status": "approved"})
    mutate(art1["gate"])
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-01T08:00:00Z", attempts={"art-1": art1}),
        _demand_record("rd-2", "p1", created_at="2026-12-01T08:00:00Z", attempts={}),
    ], snapshot_at="2026-12-09T12:00:00Z")
    report = _run_with_details(cycles, {"p1": detail}, now=NOW,
                               bindings=bindings_body([binding]), history=history)
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"], (order, case, report)
    reg = stage(report, "p1", "registered")
    assert reg["status"] == "failed" and reg["reason"] == "unreadable:registration_identity_mismatch", (
        order, case, reg,
    )
    assert reg["values"].get("visible_refs", []) == [], (order, case, reg)
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(report, "p1", downstream)["status"] != "passed", (order, case, downstream)


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
def test_r9_traced_admitted_consistent_and_optional_criterion_controls_pass(order):
    cycles, history, binding = _r7_dual_approved_cycles(order)
    art1 = _fresh_attempt("art-1", "t:1", "rd-1", "p1", day="2026-12-04",
                          status="admitted", registration={"status": "approved"})
    art1["gate"]["results"].extend([
        {"criterion_id": "schema_validity", "passed": True, "details": {}},
        {"criterion_id": "replication_notes_present", "passed": False, "details": {"has_notes": False}},
        {"criterion_id": "confidence_score", "passed": False, "details": {"score": 0.5}},
    ])
    assert art1["gate"]["results"][0]["passed"] is True
    assert art1["gate"]["results"][0]["details"]["status"] == "passed"
    assert art1["gate"]["results"][0]["details"]["failed_checks"] == []
    detail = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-01T08:00:00Z", attempts={"art-1": art1}),
        _demand_record("rd-2", "p1", created_at="2026-12-01T08:00:00Z", attempts={}),
    ], snapshot_at="2026-12-09T12:00:00Z")
    report = _run_with_details(cycles, {"p1": detail}, now=NOW,
                               bindings=bindings_body([binding]), history=history)
    assert report["verdict"] == "passed" and report["failed_personas"] == [], (order, report)
    assert [s["status"] for s in report["personas"][0]["stages"]] == ["passed"] * 9


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
def test_r9_contradictory_admitted_dates_never_shorten_overdue_registration(order):
    cycles, history, binding = _r7_dual_approved_cycles(order)
    art1 = _fresh_attempt("art-1", "t:1", "rd-1", "p1", day="2026-12-04",
                          status="admitted", registration={"status": "approved"})
    rd2_rec = _demand_record("rd-2", "p1", created_at="2026-12-01T08:00:00Z", attempts={})

    def _run_case(art3):
        detail = _detail_body("p1", [
            _demand_record("rd-1", "p1", created_at="2026-12-01T08:00:00Z",
                           attempts={"art-1": art1, "art-3": art3}),
            rd2_rec,
        ], snapshot_at="2026-12-09T12:00:00Z")
        return _run_with_details(cycles, {"p1": detail}, now=NOW,
                                 bindings=bindings_body([binding]), history=history)

    expected_unreg = (
        "stalled:admitted_without_registration"
        if order[0] == "rd-1"
        else "stalled:secondary_demand:rd-1:admitted_unregistered"
    )
    # Dec 1 gate.timestamp with attempt_day shifted to Dec 8 -> still 5-cycle overdue, running proof kept.
    # Also reverse: Dec 8 gate.timestamp with attempt_day Dec 1 -> still 5-cycle overdue, running proof kept.
    for att_day, gate_ts in (
        ("2026-12-08", "2026-12-01T10:15:00Z"),
        ("2026-12-01", "2026-12-08T10:15:00Z"),
    ):
        art3 = _fresh_attempt("art-3", "t:3", "rd-1", "p1", day=att_day, gate_ts=gate_ts,
                              status="admitted", registration_error="TimeoutError:registry")
        rep = _run_case(art3)
        assert rep["verdict"] == "failed" and rep["failed_personas"] == ["p1"], (order, att_day, gate_ts, rep)
        reg = stage(rep, "p1", "registered")
        assert reg["status"] == "failed" and reg["reason"] == expected_unreg, (order, att_day, gate_ts, reg)
        assert reg["values"]["weekday_cycles"] == 5 and reg["values"]["budget"] == 3
        for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
            assert stage(rep, "p1", downstream)["status"] == "passed", (order, downstream)

    # Non-overdue contradictory dates (Dec 5 gate.timestamp vs Dec 8 attempt_day) -> unreadable_readback, running kept.
    art3_short = _fresh_attempt("art-3", "t:3", "rd-1", "p1", day="2026-12-08", gate_ts="2026-12-05T10:15:00Z",
                                status="admitted", registration_error="TimeoutError:registry")
    rep_short = _run_case(art3_short)
    assert rep_short["verdict"] == "failed" and rep_short["failed_personas"] == ["p1"]
    assert stage(rep_short, "p1", "registered")["reason"] == "unreadable:registration_readback"
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(rep_short, "p1", downstream)["status"] == "passed", (order, downstream)

    # Positive control: consistent in-budget Dec 8 attempt_day & gate.timestamp stays pending, running kept.
    art3_ok = _fresh_attempt("art-3", "t:3", "rd-1", "p1", day="2026-12-08", gate_ts="2026-12-08T10:15:00Z",
                             status="admitted", registration_error="TimeoutError:registry")
    rep_ok = _run_case(art3_ok)
    assert rep_ok["verdict"] == "pending" and rep_ok["failed_personas"] == []
    reg_ok = stage(rep_ok, "p1", "registered")
    expected_pend = (
        "admitted_without_registration"
        if order[0] == "rd-1"
        else "secondary_demand:rd-1:admitted_without_registration"
    )
    assert reg_ok["status"] == "pending" and reg_ok["reason"] == expected_pend
    for downstream in ("candidate_visible", "consultation", "operator_decision", "admitted", "published", "running"):
        assert stage(rep_ok, "p1", downstream)["status"] == "passed", (order, downstream)


@pytest.mark.parametrize("swap_packets", [False, True])
@pytest.mark.parametrize("gate2,bt2", [
    ("gate-shared", "bt-shared"),
    ("gate-shared", "bt-2"),
    ("gate-2", "bt-shared"),
])
def test_r9_cross_persona_duplicate_receipts_fail_without_extra_gets(swap_packets, gate2, bt2):
    # Exact Codex R9 #3: p1/rd-1 and p2/rd-2 same tenant t1, created Dec 21 08Z, HOSTED_NOW,
    # different aid sharing gate_run_id and/or backtest_run_id without reused_from.
    p1_pkts = [_traced_packet("p1", d, demands=("rd-1",)) for d in ("2026-12-21", "2026-12-25")]
    p2_pkts = [_traced_packet("p2", d, demands=("rd-2",)) for d in ("2026-12-21", "2026-12-25")]
    packets = (p2_pkts + p1_pkts) if swap_packets else (p1_pkts + p2_pkts)
    details = {
        "p1": _detail_body("p1", [
            _demand_record("rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                           attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25",
                                                          gate_run_id="gate-shared", backtest_run_id="bt-shared")}),
        ]),
        "p2": _detail_body("p2", [
            _demand_record("rd-2", "p2", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                           attempts={"a2": _fresh_attempt("a2", "t:2", "rd-2", "p2", day="2026-12-25",
                                                          gate_run_id=gate2, backtest_run_id=bt2)}),
        ]),
    }
    report, calls = _run_counting_details(packets, details, now=HOSTED_NOW)
    assert sorted(calls) == ["p1", "p2"] and len(calls) == 2
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p2"]
    ev1 = stage(report, "p1", "registered")["values"]["owner_evidence"]
    ev2 = stage(report, "p2", "registered")["values"]["owner_evidence"]
    assert (ev1["fresh_latest"], ev1["duplicate_attempts"]) == (1, 0)
    assert (ev2["fresh_latest"], ev2["duplicate_attempts"]) == (0, 1)
    assert ev1["fresh_latest"] + ev2["fresh_latest"] == 1
    assert "rd-2" not in json.dumps(ev1) and "rd-1" not in json.dumps(ev2)


@pytest.mark.parametrize("order", [("rd-1", "rd-2"), ("rd-2", "rd-1")])
def test_r9_same_attempt_id_across_demands_and_personas_counted_once(order):
    # Same persona, two demands, same attempt key/candidate_id "a1" with different gate/backtest IDs.
    pkts_same = [_traced_packet("p1", d, demands=order) for d in ("2026-12-21", "2026-12-25")]
    detail_same = _detail_body("p1", [
        _demand_record("rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25",
                                                      gate_run_id="gate-1", backtest_run_id="bt-1")}),
        _demand_record("rd-2", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                       attempts={"a1": _fresh_attempt("a1", "t:2", "rd-2", "p1", day="2026-12-25",
                                                      gate_run_id="gate-2", backtest_run_id="bt-2")}),
    ])
    rep_same = _run_with_details(pkts_same, {"p1": detail_same}, now=HOSTED_NOW)
    assert rep_same["verdict"] == "failed" and rep_same["failed_personas"] == ["p1"]
    by_id = {d["demand_id"]: d for d in stage(rep_same, "p1", "registered")["values"]["open_demands"]}
    assert (by_id["rd-1"]["fresh_latest"], by_id["rd-1"]["duplicate_attempts"]) == (1, 0)
    assert (by_id["rd-2"]["fresh_latest"], by_id["rd-2"]["duplicate_attempts"]) == (0, 1)

    # Across two personas in the same tenant, both packet orders.
    p1_pkts = [_traced_packet("p1", d, demands=("rd-1",)) for d in ("2026-12-21", "2026-12-25")]
    p2_pkts = [_traced_packet("p2", d, demands=("rd-2",)) for d in ("2026-12-21", "2026-12-25")]
    pkts_x = (p2_pkts + p1_pkts) if order[0] == "rd-2" else (p1_pkts + p2_pkts)
    details_x = {
        "p1": _detail_body("p1", [
            _demand_record("rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                           attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25",
                                                          gate_run_id="gate-1", backtest_run_id="bt-1")}),
        ]),
        "p2": _detail_body("p2", [
            _demand_record("rd-2", "p2", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
                           attempts={"a1": _fresh_attempt("a1", "t:2", "rd-2", "p2", day="2026-12-25",
                                                          gate_run_id="gate-2", backtest_run_id="bt-2")}),
        ]),
    }
    rep_x, calls_x = _run_counting_details(pkts_x, details_x, now=HOSTED_NOW)
    assert len(calls_x) == 2
    assert rep_x["verdict"] == "failed" and rep_x["failed_personas"] == ["p2"]
    assert stage(rep_x, "p2", "registered")["reason"] == "stalled:search_only"
    ev1 = stage(rep_x, "p1", "registered")["values"]["owner_evidence"]
    ev2 = stage(rep_x, "p2", "registered")["values"]["owner_evidence"]
    assert (ev1["fresh_latest"], ev1["duplicate_attempts"]) == (1, 0)
    assert (ev2["fresh_latest"], ev2["duplicate_attempts"]) == (0, 1)


def test_r9_cross_persona_positive_controls_distinct_tenants_reuse_and_redaction():
    # 1. Distinct aid, gate_run_id, backtest_run_id across p1/rd-1 and p2/rd-2 -> both pending.
    p1_pkts = [_traced_packet("p1", d, demands=("rd-1",)) for d in ("2026-12-21", "2026-12-25")]
    p2_pkts = [_traced_packet("p2", d, demands=("rd-2",)) for d in ("2026-12-21", "2026-12-25")]
    r_dist, calls_dist = _run_counting_details(p1_pkts + p2_pkts, {
        "p1": _detail_body("p1", [_demand_record(
            "rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
            attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25",
                                           gate_run_id="gate-1", backtest_run_id="bt-1")},
        )]),
        "p2": _detail_body("p2", [_demand_record(
            "rd-2", "p2", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
            attempts={"a2": _fresh_attempt("a2", "t:2", "rd-2", "p2", day="2026-12-25",
                                           gate_run_id="gate-2", backtest_run_id="bt-2")},
        )]),
    }, now=HOSTED_NOW)
    assert len(calls_dist) == 2 and r_dist["verdict"] == "pending"
    assert stage(r_dist, "p1", "registered")["values"]["owner_evidence"]["fresh_latest"] == 1
    assert stage(r_dist, "p2", "registered")["values"]["owner_evidence"]["fresh_latest"] == 1

    # 2. Same IDs across two DIFFERENT tenants (t1 vs t2) stay isolated -> both pending.
    p2_t2 = [_traced_packet("p2", d, demands=("rd-2",), tenant="t2") for d in ("2026-12-21", "2026-12-25")]
    r_tenants = _run_with_details(p1_pkts + p2_t2, {
        "p1": _detail_body("p1", [_demand_record(
            "rd-1", "p1", tenant="t1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
            attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", tenant="t1", day="2026-12-25",
                                           gate_run_id="gate-same", backtest_run_id="bt-same")},
        )], tenant="t1"),
        "p2": _detail_body("p2", [_demand_record(
            "rd-2", "p2", tenant="t2", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
            attempts={"a1": _fresh_attempt("a1", "t:1", "rd-2", "p2", tenant="t2", day="2026-12-25",
                                           gate_run_id="gate-same", backtest_run_id="bt-same")},
        )], tenant="t2"),
    }, now=HOSTED_NOW)
    assert r_tenants["verdict"] == "pending"
    assert stage(r_tenants, "p1", "registered")["values"]["owner_evidence"]["fresh_latest"] == 1
    assert stage(r_tenants, "p2", "registered")["values"]["owner_evidence"]["fresh_latest"] == 1

    # 3. Explicit valid reused_from on p2/rd-2 credited only as reuse (never fresh).
    r_reuse = _run_with_details(p1_pkts + p2_pkts, {
        "p1": _detail_body("p1", [_demand_record(
            "rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
            attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25",
                                           gate_run_id="gate-1", backtest_run_id="bt-1")},
        )]),
        "p2": _detail_body("p2", [_demand_record(
            "rd-2", "p2", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
            attempts={"reuse-1": {
                **_reused_attempt("reuse-1", "t:1", "rd-2", "p2", day="2026-12-25", source_did="rd-1"),
                "reused_from": {"demand_id": "rd-1", "attempt_id": "a1", "gate_run_id": "gate-1"},
            }},
        )]),
    }, now=HOSTED_NOW)
    assert r_reuse["failed_personas"] == ["p2"]
    ev2 = stage(r_reuse, "p2", "registered")["values"]["owner_evidence"]
    assert (ev2["fresh_latest"], ev2["reused_latest"], ev2["unverified_attempts"]) == (0, 1, 0)

    # 4. Corrupt/foreign attempt on p1 does not poison p2 or leak foreign tenant ID.
    r_red = _run_with_details(p1_pkts + p2_pkts, {
        "p1": _detail_body("p1", [_demand_record(
            "rd-1", "p1", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
            attempts={"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", tenant="foreign-secret-t9",
                                           day="2026-12-25", gate_run_id="gate-1", backtest_run_id="bt-1")},
        )]),
        "p2": _detail_body("p2", [_demand_record(
            "rd-2", "p2", created_at="2026-12-21T08:00:00Z", search_reason="run_time_budget_exhausted",
            attempts={"a1": _fresh_attempt("a1", "t:1", "rd-2", "p2", day="2026-12-25",
                                           gate_run_id="gate-1", backtest_run_id="bt-1")},
        )]),
    }, now=HOSTED_NOW)
    assert r_red["failed_personas"] == ["p1"]
    assert stage(r_red, "p1", "registered")["reason"] == "unreadable:open_demands_attempt_scope_mismatch"
    assert stage(r_red, "p2", "registered")["status"] == "pending"
    assert stage(r_red, "p2", "registered")["values"]["owner_evidence"]["fresh_latest"] == 1
    assert "foreign-secret-t9" not in json.dumps(r_red)
    assert "foreign-secret-t9" not in probe.render(r_red)


def _r9_no_search_attempt_case(attempts):
    pk = _traced_packet("p1", "2026-12-25", demands=("rd-1",))
    pk["pool_autonomy"]["act"]["discovery"] = []
    rec = _demand_record("rd-1", "p1", created_at="2026-12-22T09:00:00Z", has_search=False)
    rec["discovery"] = {"template_search": {"attempts": attempts}}
    return _run_with_details([pk], {"p1": _detail_body("p1", [rec])}, now=HOSTED_NOW)


def _r9_missing_status_fresh():
    att = _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")
    att.pop("status")
    att["gate"].pop("admission_status")
    return {"a1": att}


def _r9_pending_fresh():
    att = _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")
    att["status"] = "pending"
    att["gate"]["admission_status"] = "pending"
    att["gate"]["replication_status"] = "pending"
    return {"a1": att}


def _r9_self_reused(source_did="rd-1", source_aid="r1", status="rejected"):
    att = _reused_attempt("r1", "t:1", "rd-1", "p1", day="2026-12-25", source_did=source_did)
    att["reused_from"]["attempt_id"] = source_aid
    if status is None:
        att.pop("status")
    else:
        att["status"] = status
    return {"r1": att}


@pytest.mark.parametrize("case,attempts", [
    ("fresh_status_and_admission_deleted", _r9_missing_status_fresh()),
    ("fresh_all_pending", _r9_pending_fresh()),
    ("reused_self_same_demand_and_aid", _r9_self_reused(source_did="rd-1", source_aid="r1")),
    ("reused_self_same_demand_only", _r9_self_reused(source_did="rd-1", source_aid="src-other")),
    ("reused_self_same_aid_only", _r9_self_reused(source_did="rd-src", source_aid="r1")),
    ("reused_pending_status", _r9_self_reused(source_did="rd-src", source_aid="src-other", status="pending")),
    ("reused_deleted_status", _r9_self_reused(source_did="rd-src", source_aid="src-other", status=None)),
])
def test_r9_non_terminal_or_self_reused_attempt_never_lifts_no_search_attempt(case, attempts):
    report = _r9_no_search_attempt_case(attempts)
    assert report["verdict"] == "failed" and report["failed_personas"] == ["p1"], (case, report)
    st = stage(report, "p1", "search_attempted")
    assert st["status"] == "failed" and st["reason"] == "stalled:no_search_attempt", (case, st)
    assert st["values"]["weekday_cycles"] == 3 and st["values"]["budget"] == 2, (case, st)
    ev = stage(report, "p1", "registered")["values"]["owner_evidence"]
    assert ev["unverified_attempts"] == 1 and ev["fresh_total"] == 0, (case, ev)


@pytest.mark.parametrize("gate_fields", [
    {"replication_status": "pending"}, {"paper_only": False}, {"passed": "false"},
    {"metadata": {"passed_all_required": True}}, {"metadata": {"paper_only": False}},
    {"metadata": {"source_task_id": "rd-1"}}, {"candidate_id": "r1"},
    {"timestamp": "2026-12-26T10:00:00Z"},
    {"results": [{"criterion_id": "real_backtest_validation", "passed": True}]},
])
def test_r9_contradictory_reuse_gate_cannot_prove_search(gate_fields):
    attempt = _reused_attempt("r1", "t:1", "rd-1")
    attempt["gate"] = {"gate_run_id": "gate-src-r1", **gate_fields}
    report = _r9_no_search_attempt_case({"r1": attempt})
    assert stage(report, "p1", "search_attempted")["reason"] == "stalled:no_search_attempt"
    ev = stage(report, "p1", "registered")["values"]["owner_evidence"]
    assert (ev["unverified_attempts"], ev["fresh_total"]) == (1, 0)


def test_r9_reuse_with_consistent_source_gate_only_proves_search():
    attempt = _reused_attempt("r1", "t:1", "rd-1")
    attempt["gate"] = _fresh_attempt("src-r1", "t:1", "rd-src",
                                     gate_metadata={"source_task_id": "rd-src"})["gate"]
    report = _r9_no_search_attempt_case({"r1": attempt})
    assert stage(report, "p1", "search_attempted")["status"] == "passed"
    ev = stage(report, "p1", "registered")["values"]["owner_evidence"]
    assert (ev["unverified_attempts"], ev["fresh_total"]) == (0, 0)


def test_r9_all_passing_results_cannot_prove_rejection():
    attempt = _fresh_attempt("a1", "t:1", "rd-1")
    attempt["gate"]["results"] = [{"criterion_id": "real_backtest_validation", "passed": True}]
    report = _r9_no_search_attempt_case({"a1": attempt})
    assert stage(report, "p1", "search_attempted")["reason"] == "stalled:no_search_attempt"
    assert stage(report, "p1", "registered")["values"]["owner_evidence"]["unverified_attempts"] == 1


def test_r9_valid_terminal_and_valid_reuse_controls_lift_no_search_attempt():
    # 1. Valid terminal rejected fresh attempt lifts no_search_attempt.
    r_rej = _r9_no_search_attempt_case({"a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25")})
    assert r_rej["verdict"] == "pending" and r_rej["failed_personas"] == []
    assert stage(r_rej, "p1", "search_attempted")["status"] == "passed"
    ev_rej = stage(r_rej, "p1", "registered")["values"]["owner_evidence"]
    assert (ev_rej["fresh_total"], ev_rej["unverified_attempts"]) == (1, 0)

    # 2. Valid terminal insufficient_history fresh attempt lifts no_search_attempt.
    r_ins = _r9_no_search_attempt_case({
        "a1": _fresh_attempt("a1", "t:1", "rd-1", "p1", day="2026-12-25",
                             status="insufficient_history", replication_status="insufficient_history"),
    })
    assert r_ins["verdict"] == "pending" and r_ins["failed_personas"] == []
    assert stage(r_ins, "p1", "search_attempted")["status"] == "passed"
    reg_ins = stage(r_ins, "p1", "registered")
    assert reg_ins["reason"] == "gate_rejected:insufficient_history"
    assert reg_ins["values"]["owner_evidence"]["unverified_attempts"] == 0

    # 3. Valid reused attempt from distinct demand/attempt lifts no_search_attempt (3 <= 3 pending).
    r_reuse = _r9_no_search_attempt_case({
        "r1": _reused_attempt("r1", "t:1", "rd-1", "p1", day="2026-12-25", source_did="rd-src"),
    })
    assert r_reuse["verdict"] == "pending" and r_reuse["failed_personas"] == []
    assert stage(r_reuse, "p1", "search_attempted")["status"] == "passed"
    reg_reuse = stage(r_reuse, "p1", "registered")
    assert reg_reuse["status"] == "pending" and reg_reuse["reason"] == "search_only"
    ev_reuse = reg_reuse["values"]["owner_evidence"]
    assert (ev_reuse["reused_total"], ev_reuse["fresh_total"], ev_reuse["unverified_attempts"]) == (1, 0, 0)

    # 4. Same valid reuse on older demand (created Dec 18, past 3 cycles) still fails stalled:search_only.
    pk = _traced_packet("p1", "2026-12-25", demands=("rd-1",))
    pk["pool_autonomy"]["act"]["discovery"] = []
    old_rec = _demand_record("rd-1", "p1", created_at="2026-12-18T09:00:00Z", has_search=False)
    old_rec["discovery"] = {"template_search": {
        "attempts": {"r1": _reused_attempt("r1", "t:1", "rd-1", "p1", day="2026-12-25", source_did="rd-src")},
    }}
    r_old = _run_with_details([pk], {"p1": _detail_body("p1", [old_rec])}, now=HOSTED_NOW)
    assert r_old["verdict"] == "failed"
    assert stage(r_old, "p1", "search_attempted")["status"] == "passed"
    assert stage(r_old, "p1", "registered")["reason"] == "stalled:search_only"
