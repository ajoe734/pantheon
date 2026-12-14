"""Replay recorded hosted parked orders through operator/market pauses and cutover."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.execution.lean_runtime import paper_signal_producer as psp
from services.execution.lean_runtime.intraday_settlement import index_slot_id, parse_ts, settle
from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
from services.execution.lean_runtime.signal_consumer import SignalConsumer
from services.execution.lean_runtime.test_paper_signal_producer import recorded_parked_decision, retirement_r2_case

NOW = "2026-12-03T02:00:00Z"


def world(paused_at="2026-12-02T00:30:00Z", *, replacement=True, reason="operator_requested_pause"):
    producer, stores, old, new, pending = retirement_r2_case(with_replacement_decision=False)
    record = pending[0]
    # The full frozen hosted envelope (2317.TW, portfolio members, expression,
    # correlation and sizing) is retained; only the replay clocks are shifted.
    record["plan"].update(decision_day="2026-12-01", target_day="2026-12-02",
        decision_time="2026-12-01T07:00:00Z", execution_target_bar_start="2026-12-02T01:00:00Z",
        expires_at="2026-12-03T00:55:00Z")
    record["decision_out"]["timestamp"] = "2026-12-01T07:00:00Z"
    old["retired_at"] = "2026-12-02T10:00:00Z"
    destination = new if replacement else old
    if not replacement:
        old.pop("retired_at")
        old.pop("replacement_binding_id")
    destination["status"] = "paused"
    destination.setdefault("metadata", {})["session_admission"] = {
        "reason_code": reason, "paused_at": paused_at, "paused_by": "pantheon-dev-admin-test",
        "pause_policy": "until_resume", "pause_expires_at": None,
    }
    if reason == "operator_requested_pause":
        destination["metadata"]["operator_pause_window"] = {
            **{k: destination["metadata"]["session_admission"][k] for k in ("reason_code", "paused_at", "paused_by")},
            "resumed_at": None, "resumed_by": None,
        }
    store = stores[old["binding_id"]] = InMemoryPendingSignalStore()
    store.put_decision_record(index_slot_id(old["binding_id"], "2026-12-01", 0), {"decision_id": record["decision_id"]})
    store.put_decision_record(record["decision_id"] + "#intraday-pending", record)
    return producer, stores, old, destination, record


def resume(destination):
    destination["status"] = "active"
    destination["metadata"]["session_admission"] = {"reason_code": None, "paused_at": None, "resumed_at": NOW}
    window = destination["metadata"].get("operator_pause_window")
    if window:
        window.update(resumed_at=NOW, resumed_by="pantheon-dev-admin-test")


@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("paused_at,expired", [("2026-12-02T00:30:00Z", True),
                                               ("2026-12-02T03:06:23.284798Z", False)])
def test_operator_pause_replays_hosted_open_before_and_inside_pause(replacement, paused_at, expired):
    producer, stores, old, destination, pending = world(paused_at, replacement=replacement)
    bindings = [old, destination] if replacement else [old]
    store = stores[old["binding_id"]]
    did = pending["decision_id"]
    before = deepcopy(store._decision_records)
    producer._produce_current = Mock(return_value=0)
    assert sum(producer.tick(bindings, "2026-12-02T10:10:00Z").values()) == 0
    assert store._decision_records == before  # no settlement, grade, journey or marker writes
    producer._produce_current.assert_not_called()
    assert producer.degraded_bindings == {}
    assert producer.settlement_waits[0]["reason"] == ("successor_paused" if replacement else "operator_paused_hold")
    health = {}
    psp._update_producer_health(health, producer, bindings, "2026-12-02T10:10:00Z", None)
    assert health["status"] == "ok" and health["functional_status"] == "ok"
    resume(destination)
    assert sum(producer.tick(bindings, NOW).values()) == (0 if expired else 1)
    settled = store.get_decision_record(did + "#intraday-settlement")
    if expired:
        assert settled["reason"] == "operator_paused" and settled["status"] == "expired_no_price"
        assert settled["fill"] is None and settled["target_day"] == "2026-12-02"
        assert store.get_decision_record(did + "#intraday-enqueued") is None
        journey = store.get_decision_record(did + "#journey")
        event = producer._telemetry_for(destination).events[-1]
        assert event["journey_id"] == journey["journey_id"]
        assert event["metadata"]["reason_code"] == "operator_paused"
        assert event["metadata"]["reason_detail"]["target_day"] == "2026-12-02"
        # Expired carriers release counterfactual rows exactly like price expiries.
        from services.execution.lean_runtime.paper_signal_producer import _carrier_still_holds
        assert not _carrier_still_holds(store, did, "old-graded-decision")
        assert all(s.queue_depth() == 0 for s in stores.values())
    else:
        assert settled["status"] == "settled" and settled["fill"]["price"] == 220
        assert parse_ts(settled["fill"]["bar_start"]) == parse_ts("2026-12-02T01:00:00Z")
        signal = stores[destination["binding_id"]].get_pending()[0]
        assert signal["timestamp"] == NOW
        assert signal["metadata"]["decision_origin"]["decision_time"] == pending["decision_out"]["timestamp"]
        consumer = SignalConsumer(stores[destination["binding_id"]])
        algo = SimpleNamespace(Time=parse_ts(NOW))
        assert consumer._staleness_reason(pending["decision_out"], algo) == "stale_signal"
        assert consumer._staleness_reason(signal, algo) is None
    assert sum(producer.tick(bindings, NOW).values()) == 0


@pytest.mark.parametrize("paused_at", ["2026-12-02T00:30:00Z", "2026-12-02T05:30:00Z"])
def test_market_pause_holds_without_expiring_any_target(paused_at):
    producer, stores, old, destination, pending = world(paused_at, reason="market_input_stale")
    assert sum(producer.tick([old, destination], "2026-12-02T10:10:00Z").values()) == 0
    assert stores[old["binding_id"]].get_decision_record(pending["decision_id"] + "#intraday-settlement") is None
    resume(destination)
    assert sum(producer.tick([old, destination], NOW).values()) == 1
    assert stores[old["binding_id"]].get_decision_record(pending["decision_id"] + "#intraday-settlement")["status"] == "settled"


def test_paused_successor_closes_before_record_retention_not_silently_at_day_45():
    producer, stores, old, destination, pending = world()
    assert sum(producer.tick([old, destination], "2026-12-30T07:01:00Z").values()) == 0
    settled = stores[old["binding_id"]].get_decision_record(pending["decision_id"] + "#intraday-settlement")
    assert settled["reason"] == "held_past_discovery_window" and settled["fill"] is None
    assert all(s.queue_depth() == 0 for s in stores.values())
    assert producer.degraded_bindings == {}


DEADLINE = "2026-12-30T07:00:00Z"


@pytest.mark.parametrize("paused_at,reason", [
    ("2026-12-02T00:30:00Z", "operator_paused"),
    ("2026-12-02T03:06:23.284798Z", "held_past_retention"),
])
def test_standalone_operator_hold_closes_at_deadline_and_resume_is_immutable(paused_at, reason):
    from services.execution.lean_runtime.paper_signal_producer import _carrier_still_holds
    producer, stores, binding, _, pending = world(paused_at, replacement=False)
    store = stores[binding["binding_id"]]
    did = pending["decision_id"]
    store._decision_records[did + "#intraday-pending"]["grading_marks"] = [["prior", {"status": "done"}]]
    producer._produce_current = Mock(return_value=0)
    producer._daily_bar_reader = Mock(side_effect=AssertionError("hold must not read prices"))
    before = deepcopy(store._decision_records)
    assert producer.tick([binding], "2026-12-30T06:59:59Z") == {binding["binding_id"]: 0}
    assert store._decision_records == before
    assert producer.settlement_waits[0]["reason"] == "operator_paused_hold"
    assert _carrier_still_holds(store, did, "prior")
    assert producer.tick([binding], DEADLINE) == {binding["binding_id"]: 0}
    producer._produce_current.assert_not_called()
    producer._daily_bar_reader.assert_not_called()
    settled = store.get_decision_record(did + "#intraday-settlement")
    assert settled["status"] == "expired_no_price" and settled["reason"] == reason
    assert settled["fill"] is None and settled["target_day"] == "2026-12-02"
    assert settled["hold_reason"] == "operator_paused_hold"
    assert settled["operator_pause_window"]["resumed_at"] is None
    assert parse_ts(settled["expired_at"]) == parse_ts(DEADLINE)
    assert store.get_decision_record(did + "#intraday-enqueued") is None and store.queue_depth() == 0
    assert store.get_decision_record(did + "#intraday-grade") is None
    assert not _carrier_still_holds(store, did, "prior")
    journey = store.get_decision_record(did + "#journey")
    assert journey["metadata"]["target_day"] == "2026-12-02"
    event = producer._telemetry_for(binding).events[-1]
    assert event["journey_id"] == journey["journey_id"]
    assert event["metadata"]["reason_code"] == reason
    assert event["metadata"]["reason_detail"]["target_day"] == "2026-12-02"
    assert producer.degraded_bindings == {}
    health = {}
    psp._update_producer_health(health, producer, [binding], DEADLINE, None)
    assert health["status"] == "ok" and health["functional_status"] == "ok"
    assert producer.tick([binding], DEADLINE) == {binding["binding_id"]: 0}
    closed = deepcopy(store._decision_records)
    events = deepcopy(producer._telemetry_for(binding).events)
    resume(binding)
    binding["metadata"]["operator_pause_window"]["resumed_at"] = "2026-12-31T02:00:00Z"
    producer._daily_bar_reader = lambda *_: []
    assert producer.tick([binding], "2026-12-31T02:00:00Z") == {binding["binding_id"]: 0}
    assert store._decision_records == closed
    assert producer._telemetry_for(binding).events == events
    assert store.queue_depth() == 0


@pytest.mark.parametrize("reason", ["market_input_stale", "market_input_missing", "market_input_invalid"])
def test_standalone_market_pause_never_closes_at_operator_deadline(reason):
    producer, stores, binding, _, pending = world(replacement=False, reason=reason)
    # Even an old operator window must not make a later market pause terminal.
    binding["metadata"]["operator_pause_window"] = {
        "reason_code": "operator_requested_pause", "paused_at": "2026-12-02T00:30:00Z", "resumed_at": None}
    before = deepcopy(stores[binding["binding_id"]]._decision_records)
    assert not producer._hold_deadline_reached(binding, pending, parse_ts(DEADLINE))
    assert producer.tick([binding], DEADLINE) == {binding["binding_id"]: 0}
    assert stores[binding["binding_id"]]._decision_records == before
    assert producer.degraded_bindings == {}


def test_operator_hold_discovery_window_and_replacement_guards():
    producer, _, binding, _, pending = world(replacement=False)
    # A late decision clock can make the 45-day index horizon win instead.
    pending["plan"]["decision_time"] = "2026-12-25T07:00:00Z"
    assert not producer._hold_deadline_reached(binding, pending, parse_ts("2027-01-13T07:00:00Z"))
    assert producer._hold_deadline_reached(binding, pending, parse_ts("2027-01-14T07:00:00Z"))
    binding["replacement_binding_id"] = "a-forward-successor"
    assert not producer._hold_deadline_reached(binding, pending, parse_ts("2027-01-14T07:00:00Z"))


def test_operator_hold_retries_terminal_journey_delivery_while_paused():
    producer, stores, binding, _, pending = world(replacement=False)
    emitter = producer._telemetry_for(binding)
    emit = emitter.emit_payload
    emitter.emit_payload = lambda payload: False
    producer.tick([binding], DEADLINE)
    store = stores[binding["binding_id"]]
    did = pending["decision_id"]
    assert store.get_decision_record(did + "#intraday-settlement")["reason"] == "operator_paused"
    assert store.get_decision_record(did + "#lifecycle-sent:expired_no_price") is None
    emitter.emit_payload = emit
    producer.tick([binding], "2026-12-30T07:01:00Z")
    assert store.get_decision_record(did + "#lifecycle-sent:expired_no_price")["reason_code"] == "operator_paused"
    assert producer.degraded_bindings == {} and store.queue_depth() == 0


def test_discovery_carries_only_unreplaced_operator_pauses_as_hold_only(monkeypatch):
    producer, stores, binding, _, pending = world(replacement=False)
    market = deepcopy(binding)
    market["binding_id"] = "market-paused"
    market["metadata"]["session_admission"]["reason_code"] = "market_input_stale"
    market["metadata"].pop("operator_pause_window")
    resumed = deepcopy(binding)
    resumed["binding_id"] = "old-operator-window"
    resumed["metadata"]["operator_pause_window"]["resumed_at"] = NOW
    replaced = deepcopy(binding)
    replaced.update(binding_id="already-replaced", replacement_binding_id="another-binding")
    live = deepcopy(binding)
    live.update(binding_id="live", deployment_mode="live")
    details = {b["binding_id"]: b for b in (binding, market, resumed, replaced, live)}
    requests = []
    def read(request, **kwargs):
        assert request.get_method() == "GET"
        requests.append(request.full_url)
        payload = ({"bindings": [], "excluded": list(details.values())} if "desired-state?" in request.full_url
                   else details[request.full_url.rsplit("/", 1)[-1]])
        return io.BytesIO(json.dumps(payload).encode())
    monkeypatch.setattr("urllib.request.urlopen", read)
    snapshot = []
    found = psp.fetch_eligible_paper_bindings("http://runtime-manager", now_iso=NOW,
        raise_on_error=True, discovery_snapshot=snapshot)
    assert found == [binding] and snapshot == [binding]
    assert len(requests) == 2  # the ordinary list plus one authoritative detail GET
    producer._produce_current = Mock(side_effect=AssertionError("paused strategy invoked"))
    before = deepcopy(stores[binding["binding_id"]]._decision_records)
    assert producer.tick(found, NOW) == {binding["binding_id"]: 0}
    assert stores[binding["binding_id"]]._decision_records == before
    assert producer.degraded_bindings == {}


def test_standalone_hold_discovery_requires_authoritative_read(monkeypatch):
    _, _, binding, _, _ = world(replacement=False)
    def read(request, **kwargs):
        if "desired-state?" in request.full_url:
            return io.BytesIO(json.dumps({"bindings": [], "excluded": [binding]}).encode())
        raise OSError("standalone hold detail unavailable")
    monkeypatch.setattr("urllib.request.urlopen", read)
    with pytest.raises(OSError, match="standalone hold detail unavailable"):
        psp.fetch_eligible_paper_bindings("http://runtime-manager", now_iso=NOW, raise_on_error=True)


def test_standalone_discovery_revalidates_operator_window_after_detail_read(monkeypatch):
    _, _, binding, _, _ = world(replacement=False)
    authoritative = deepcopy(binding)
    authoritative["metadata"]["operator_pause_window"]["resumed_at"] = NOW
    def read(request, **kwargs):
        payload = ({"bindings": [], "excluded": [binding]} if "desired-state?" in request.full_url else authoritative)
        return io.BytesIO(json.dumps(payload).encode())
    monkeypatch.setattr("urllib.request.urlopen", read)
    assert psp.fetch_eligible_paper_bindings("http://runtime-manager", now_iso=NOW, raise_on_error=True) == []


@pytest.mark.parametrize("paused_at", ["2026-12-02T00:30:00Z", "2026-12-02T03:06:23.284798Z"])
def test_probe_accepts_deadline_close_and_rejects_corruption_before_and_after_resume(paused_at):
    probe = load_probe("paper-parked-operator-pause")
    producer, stores, binding, _, pending = world(paused_at, replacement=False)
    store = stores[binding["binding_id"]]
    store_for = lambda _: store
    report = probe.check([binding], store_for, now=parse_ts(DEADLINE))
    assert report["exit_code"] == 1 and report["failures"] == ["held_past_limit_without_outcome:" + pending["decision_id"]]
    producer.tick([binding], DEADLINE)
    before = deepcopy(store._decision_records)
    assert probe.check([binding], store_for, now=parse_ts(DEADLINE))["exit_code"] == 0
    assert store._decision_records == before
    resume(binding)
    binding["metadata"]["operator_pause_window"]["resumed_at"] = "2026-12-31T02:00:00Z"
    assert probe.check([binding], store_for, now=parse_ts("2026-12-31T02:00:00Z"))["exit_code"] == 0
    did = pending["decision_id"]
    receipt = store._decision_records.pop(did + "#lifecycle-sent:expired_no_price")
    assert probe.check([binding], store_for, now=parse_ts(DEADLINE))["exit_code"] == 77
    store._decision_records[did + "#lifecycle-sent:expired_no_price"] = receipt
    settled = store._decision_records[did + "#intraday-settlement"]
    for key, value in [("reason", "held_past_discovery_window"), ("target_day", "2026-12-03"),
                       ("expired_at", "2026-12-29T07:00:00Z"), ("fill", {"price": 220})]:
        original = settled[key]
        settled[key] = value
        assert probe.check([binding], store_for, now=parse_ts(DEADLINE))["exit_code"] == 1
        settled[key] = original
    store.put_decision_record(did + "#intraday-enqueued", {"released_to_binding_id": binding["binding_id"]})
    assert probe.check([binding], store_for, now=parse_ts(DEADLINE))["exit_code"] == 1


def test_discovery_hydrates_paused_successor_once_and_validates_shared_lineage(monkeypatch):
    producer, stores, old, destination, pending = world()
    details = {b["binding_id"]: b for b in (old, destination)}
    requests = []
    def read(request, **kwargs):
        requests.append(request.full_url)
        if "desired-state?" in request.full_url:
            payload = {"bindings": [], "excluded": list(details.values())}
        else:
            payload = details[request.full_url.rsplit("/", 1)[-1]]
        return io.BytesIO(json.dumps(payload).encode())
    monkeypatch.setattr("urllib.request.urlopen", read)
    found = psp.fetch_eligible_paper_bindings("http://runtime-manager", now_iso=NOW, raise_on_error=True)
    assert {b["binding_id"] for b in found} == set(details)
    assert len(requests) == 3
    assert producer._shared_successor(old, {b["binding_id"]: b for b in found}) == destination
    destination["runtime_id"] = "other-runtime"
    assert producer._shared_successor(old, details) is None


def test_unreadable_paused_successor_never_triggers_fallback_supersession(monkeypatch):
    _, _, old, destination, _ = world()
    def read(request, **kwargs):
        if "desired-state?" in request.full_url:
            payload = {"bindings": [], "excluded": [old, destination]}
        elif request.full_url.endswith(old["binding_id"]):
            payload = old
        else:
            raise OSError("successor detail unavailable")
        return io.BytesIO(json.dumps(payload).encode())
    monkeypatch.setattr("urllib.request.urlopen", read)
    assert psp.fetch_eligible_paper_bindings("http://runtime-manager", now_iso=NOW, raise_on_error=True) == []
    with pytest.raises(ValueError, match="discovery incomplete"):
        psp.fetch_eligible_paper_bindings("http://runtime-manager", now_iso=NOW,
                                         raise_on_error=True, require_retired_complete=True)


def load_probe(name):
    path = Path(__file__).resolve().parents[3] / "acceptance/probes" / name
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("paused_at", ["2026-12-02T00:30:00Z", "2026-12-02T03:06:23.284798Z"])
def test_read_only_probe_checks_real_held_then_resumed_outcomes(replacement, paused_at):
    probe = load_probe("paper-parked-operator-pause")
    producer, stores, old, destination, pending = world(paused_at, replacement=replacement)
    bindings = [old, destination] if replacement else [old]
    store_for = lambda bid: stores[bid]
    assert probe.check(bindings, store_for, now=parse_ts(NOW))["exit_code"] == 0
    resume(destination)
    assert probe.check(bindings, store_for, now=parse_ts(NOW))["exit_code"] == 77
    producer.tick(bindings, NOW)
    before = {bid: deepcopy(s._decision_records) for bid, s in stores.items()}
    assert probe.check(bindings, store_for, now=parse_ts(NOW))["exit_code"] == 0
    assert {bid: s._decision_records for bid, s in stores.items()} == before
    did = pending["decision_id"]
    settled = stores[old["binding_id"]]._decision_records[did + "#intraday-settlement"]
    settled.update(status="expired_no_price", fill=None, reason="superseded_by_publication")
    assert probe.check(bindings, store_for, now=parse_ts(NOW))["exit_code"] == 1


def test_both_retirement_probes_preserve_pending_paused_successor():
    producer, stores, old, destination, pending = world(reason="market_input_stale")
    bindings = [old, destination]
    since = parse_ts("2026-12-01T00:00:00Z")
    report = psp.retirement_acceptance_report(bindings, lambda bid: stores[bid],
        lambda rid, bid: pytest.fail("pending hold must not query runtime execution"), now=parse_ts(NOW), since=since)
    assert report["exit_code"] == 77 and not report["failures"]
    assert report["waiting"] == ["successor_paused:" + pending["decision_id"]]
    probe = load_probe("paper-parked-decision-superseded")
    report = probe.check(bindings, lambda bid: stores[bid], lambda _: {}, now=parse_ts(NOW), since=since)
    assert report["exit_code"] == 77 and not report["failures"]
    assert "successor_paused:" + pending["decision_id"] in report["waiting"]
    stores[old["binding_id"]].put_decision_record(pending["decision_id"] + "#intraday-settlement", {
        "status": "expired_no_price", "fill": None, "reason": "superseded_by_publication",
        "retired_binding_id": old["binding_id"]})
    assert probe.check(bindings, lambda bid: stores[bid], lambda _: {}, now=parse_ts(NOW), since=since)["exit_code"] == 1
    assert psp.retirement_acceptance_report(bindings, lambda bid: stores[bid], lambda rid, bid: {},
        now=parse_ts(NOW), since=since)["exit_code"] == 1


def test_settled_without_marker_waits_for_release_even_when_successor_pauses():
    _, stores, old, destination, pending = world(reason="market_input_stale")
    did = pending["decision_id"]
    stores[old["binding_id"]].put_decision_record(did + psp.SETTLEMENT_RECORD_SUFFIX, {
        "status": "settled", "fill": {"price": 220}, "retired_binding_id": old["binding_id"]})
    for status, reason in (("paused", "successor_paused"), ("active", "release_pending")):
        destination["status"] = status
        report = psp.retirement_acceptance_report(
            [old, destination], stores.__getitem__, lambda *_: pytest.fail("no release yet"),
            history=lambda: pytest.fail("no release yet"), now=parse_ts(NOW), since=parse_ts("2026-12-01T00:00:00Z"))
        assert report["exit_code"] == 77 and not report["failures"]
        assert report["waiting"] == [reason + ":" + did]


def test_operator_expiry_releases_counterfactual_carrier_marks():
    from services.execution.lean_runtime.paper_signal_producer import _carrier_still_holds
    producer, stores, old, destination, pending = world()
    store = stores[old["binding_id"]]
    did = pending["decision_id"]
    store._decision_records[did + "#intraday-pending"]["grading_marks"] = [["prior", {"status": "done"}]]
    assert _carrier_still_holds(store, did, "prior")
    resume(destination)
    producer.tick([old, destination], NOW)
    assert not _carrier_still_holds(store, did, "prior")


def test_probe_no_sample_skips_and_record_bound_fails_closed():
    probe = load_probe("paper-parked-operator-pause")
    assert probe.check([], lambda _: None, now=parse_ts(NOW))["exit_code"] == 77
    class TooMany:
        def get_decision_record(self, key):
            return {"decision_id": "indexed-decision"}
    with pytest.raises(ValueError, match="bound exceeded"):
        list(probe.indexed(TooMany(), "rb", parse_ts(NOW)))


def test_retired_waiting_open_then_real_weekday_close_pause_then_recovery():
    producer, stores, old, destination, pending = world(reason="market_input_stale")
    official_reader = producer._daily_bar_reader
    producer._daily_bar_reader = lambda *_: []
    destination["status"] = "active"
    # D's open precedes D's publication, but its timely reconciled row cannot
    # yet be read. At the next weekday close the successor becomes market-paused.
    assert sum(producer.tick([old, destination], "2026-12-02T10:10:00Z").values()) == 0
    destination["status"] = "paused"
    destination["metadata"]["session_admission"].update(paused_at="2026-12-03T05:30:00Z")
    producer._daily_bar_reader = official_reader
    assert sum(producer.tick([old, destination], "2026-12-03T05:30:00Z").values()) == 0
    assert stores[old["binding_id"]].get_decision_record(pending["decision_id"] + "#intraday-settlement") is None
    destination["status"] = "active"
    destination["metadata"]["session_admission"].update(reason_code=None, resumed_at="2026-12-03T06:45:00Z")
    assert sum(producer.tick([old, destination], "2026-12-03T06:45:00Z").values()) == 1
    settled = stores[old["binding_id"]].get_decision_record(pending["decision_id"] + "#intraday-settlement")
    assert settled["status"] == "settled" and settled["fill"]["price"] == 220


def _hosted_20261208_pause_chain():
    """Replay the 2026-12-08 hosted Hengyue binding chain and real recorded envelopes."""
    raw, template = recorded_parked_decision()
    probe_now = parse_ts("2026-12-08T09:10:00Z")
    active_id = "rb-d2ad01c55c6b4d249260c1f93f74def5"
    middle_id = "rb-2b0df30559154a93902c209b0318d95c"
    predecessor_id = "rb-3516fc86e6f84649a499fc89f3c562b3"
    pause_window = {
        "reason_code": "operator_requested_pause",
        "paused_at": "2026-12-08T00:50:30.626794Z",
        "paused_by": "pantheon-dev-admin-test",
        "resumed_at": "2026-12-08T01:10:31.173542Z",
        "resumed_by": "pantheon-dev-admin-test",
    }
    predecessor = {
        **deepcopy(template),
        "binding_id": predecessor_id,
        "status": "retired",
        "deployment_mode": "paper",
        "retired_at": "2026-11-18T07:00:02Z",
        "replacement_binding_id": middle_id,
        "metadata": {},
    }
    middle = {
        **deepcopy(template),
        "binding_id": middle_id,
        "status": "retired",
        "deployment_mode": "paper",
        "effective_at": "2026-11-18T07:00:02Z",
        "retired_at": "2026-11-25T07:00:02Z",
        "replacement_binding_id": active_id,
        "metadata": {"replacement_kind": "forward", "replacement_parent_binding_id": predecessor_id},
    }
    active = {
        **deepcopy(template),
        "binding_id": active_id,
        "status": "active",
        "deployment_mode": "paper",
        "effective_at": "2026-11-25T07:00:02Z",
        "metadata": {
            "replacement_kind": "forward",
            "replacement_parent_binding_id": middle_id,
            "session_admission": {"reason_code": None, "paused_at": None, "resumed_at": pause_window["resumed_at"]},
            "operator_pause_window": deepcopy(pause_window),
        },
    }
    active.pop("retired_at", None)
    active.pop("replacement_binding_id", None)

    def make_pending(binding, did, *, direction, decision_day, target_day, decision_ts, target_bar, expires_at):
        pending = deepcopy(raw["#intraday-pending"])
        pending.update(decision_id=did, binding_id=binding["binding_id"], direction=direction)
        pending.pop("grading_marks", None)
        pending["plan"].update(
            decision_day=decision_day,
            target_day=target_day,
            decision_time=decision_ts,
            execution_target_bar_start=target_bar,
            expires_at=expires_at,
        )
        out = pending["decision_out"]
        out.update(
            decision_id=did,
            signal_id="sig-" + did,
            run_id="run-" + did,
            timestamp=decision_ts,
            binding_id=binding["binding_id"],
            action=direction,
        )
        out["metadata"].update(decision_id=did)
        return pending

    stores = {
        predecessor_id: InMemoryPendingSignalStore(),
        middle_id: InMemoryPendingSignalStore(),
        active_id: InMemoryPendingSignalStore(),
    }

    # (2) Hosted pause sample: HOLD decided 12-07T06:59:12Z targeting 12-08 09:00+08:00.
    did_pause = f"dec-{active_id}-3cbc0494bd12db1471b9744c"
    pending_pause = make_pending(
        active,
        did_pause,
        direction="HOLD",
        decision_day="2026-12-07",
        target_day="2026-12-08",
        decision_ts="2026-12-07T06:59:12Z",
        target_bar="2026-12-08T09:00:00+08:00",
        expires_at="2026-12-09T08:55:00+08:00",
    )
    stores[active_id].put_decision_record(index_slot_id(active_id, "2026-12-07", 0), {"decision_id": did_pause})
    stores[active_id].put_decision_record(did_pause + "#intraday-pending", pending_pause)
    stores[active_id].put_decision_record(did_pause + "#intraday-settlement", {
        **pending_pause,
        "status": "expired_no_price",
        "reason": "operator_paused",
        "fill": None,
        "expired_at": "2026-12-08T01:11:00Z",
        "target_day": "2026-12-08",
        "operator_pause_window": deepcopy(pause_window),
    })
    stores[active_id].put_decision_record(did_pause + "#journey", {
        "journey_id": "jrn-" + did_pause,
        "metadata": {"target_day": "2026-12-08"},
    })
    stores[active_id].put_decision_record(did_pause + "#lifecycle-sent:expired_no_price", {
        "event_id": "evt-" + did_pause,
        "reason_code": "operator_paused",
        "target_day": "2026-12-08",
    })

    # (3) Ordinary post-resume trading: decided 12-08T06:43:58Z targeting 12-09, unsettled.
    did_after = f"dec-{active_id}-0000000000007a2264397444"
    pending_after = make_pending(
        active,
        did_after,
        direction="BUY",
        decision_day="2026-12-08",
        target_day="2026-12-09",
        decision_ts="2026-12-08T06:43:58Z",
        target_bar="2026-12-09T09:00:00+08:00",
        expires_at="2026-12-10T08:55:00+08:00",
    )
    stores[active_id].put_decision_record(index_slot_id(active_id, "2026-12-08", 0), {"decision_id": did_after})
    stores[active_id].put_decision_record(did_after + "#intraday-pending", pending_after)

    # (4) Predecessor legacy record written before PR #8124 (no target_open_before_retirement key).
    did_legacy = f"dec-{predecessor_id}-4fa7e6314d0fb12dbbe9f8e2"
    pending_legacy = make_pending(
        predecessor,
        did_legacy,
        direction="SELL",
        decision_day="2026-11-17",
        target_day="2026-11-18",
        decision_ts="2026-11-17T23:47:14Z",
        target_bar="2026-11-18T09:00:00+08:00",
        expires_at="2026-11-19T08:55:00+08:00",
    )
    legacy_settlement = {
        **pending_legacy,
        "status": "expired_no_price",
        "reason": "superseded_by_publication",
        "expired_at": "2026-11-18T07:00:02Z",
        "retired_at": "2026-11-18T07:00:02Z",
        "retired_binding_id": predecessor_id,
        "replacement_binding_id": middle_id,
        "target_day": "2026-11-18",
        "fill": None,
        "settlement_mode": "delayed_simulated",
    }

    return {
        "now": probe_now,
        "bindings": [predecessor, middle, active],
        "active": active,
        "predecessor": predecessor,
        "stores": stores,
        "did_pause": did_pause,
        "did_after": did_after,
        "did_legacy": did_legacy,
        "pending_legacy": pending_legacy,
        "legacy_settlement": legacy_settlement,
        "make_pending": make_pending,
    }


def test_probe_hosted_pause_sample_skips_post_resume_and_isolates_legacy_superseded():
    probe = load_probe("paper-parked-operator-pause")
    ctx = _hosted_20261208_pause_chain()
    stores = ctx["stores"]
    store_for = lambda bid: stores[bid]
    active = ctx["active"]
    predecessor = ctx["predecessor"]

    # (a) Operator-paused HOLD sample plus unsettled decision parked after resumed_at (and at exact resumed_at) -> exit 0.
    did_at_resume = f"dec-{active['binding_id']}-at-resumed-at"
    pending_at_resume = ctx["make_pending"](
        active,
        did_at_resume,
        direction="BUY",
        decision_day="2026-12-08",
        target_day="2026-12-09",
        decision_ts=active["metadata"]["operator_pause_window"]["resumed_at"],
        target_bar="2026-12-09T09:00:00+08:00",
        expires_at="2026-12-10T08:55:00+08:00",
    )
    stores[active["binding_id"]].put_decision_record(
        index_slot_id(active["binding_id"], "2026-12-08", 1), {"decision_id": did_at_resume}
    )
    stores[active["binding_id"]].put_decision_record(did_at_resume + "#intraday-pending", pending_at_resume)

    before = {bid: deepcopy(s._decision_records) for bid, s in stores.items()}
    report_a = probe.check(ctx["bindings"], store_for, now=ctx["now"])
    assert report_a["exit_code"] == 0
    assert report_a["failures"] == []
    assert report_a["waiting"] == []
    assert report_a["legacy"] == []
    assert [row["decision_id"] for row in report_a["decisions"]] == [ctx["did_pause"]]
    assert report_a["decisions"][0]["operator_window_covers_target"] is True
    assert {bid: s._decision_records for bid, s in stores.items()} == before

    # (b) Same chain plus retired predecessor superseded_by_publication record without target_open_before_retirement -> exit 0 with 1 legacy entry.
    pred_store = stores[predecessor["binding_id"]]
    pred_store.put_decision_record(
        index_slot_id(predecessor["binding_id"], "2026-11-17", 0), {"decision_id": ctx["did_legacy"]}
    )
    pred_store.put_decision_record(ctx["did_legacy"] + "#intraday-pending", ctx["pending_legacy"])
    pred_store.put_decision_record(ctx["did_legacy"] + "#intraday-settlement", deepcopy(ctx["legacy_settlement"]))
    before_b = {bid: deepcopy(s._decision_records) for bid, s in stores.items()}
    report_b = probe.check(ctx["bindings"], store_for, now=ctx["now"])
    assert report_b["exit_code"] == 0
    assert report_b["failures"] == []
    assert report_b["waiting"] == []
    assert report_b["legacy"] == ["pre_r2_superseded:" + ctx["did_legacy"]]
    assert [row["decision_id"] for row in report_b["decisions"]] == [ctx["did_pause"]]
    assert {bid: s._decision_records for bid, s in stores.items()} == before_b

    # Legacy alone (without any in-scope pause sample) must wait with exit 77 rather than pass.
    only_legacy_stores = {
        predecessor["binding_id"]: pred_store,
        ctx["bindings"][1]["binding_id"]: InMemoryPendingSignalStore(),
        active["binding_id"]: InMemoryPendingSignalStore(),
    }
    report_legacy_only = probe.check(ctx["bindings"], lambda bid: only_legacy_stores[bid], now=ctx["now"])
    assert report_legacy_only["exit_code"] == 77
    assert report_legacy_only["decisions"] == []
    assert report_legacy_only["failures"] == []
    assert report_legacy_only["legacy"] == ["pre_r2_superseded:" + ctx["did_legacy"]]

    # (c) That same predecessor record carrying target_open_before_retirement=True (or False) keeps eligible_open_expired failure.
    for flag in (True, False):
        pred_store._decision_records[ctx["did_legacy"] + "#intraday-settlement"] = {
            **ctx["legacy_settlement"],
            "target_open_before_retirement": flag,
        }
        report_c = probe.check(ctx["bindings"], store_for, now=ctx["now"])
        assert report_c["exit_code"] == 1
        assert report_c["failures"] == ["eligible_open_expired:" + ctx["did_legacy"]]
        assert report_c["legacy"] == []

    # Restore legacy record without the key before testing (d).
    pred_store._decision_records[ctx["did_legacy"] + "#intraday-settlement"] = deepcopy(ctx["legacy_settlement"])

    # (d) A decision parked before resumed_at and still unsettled still waits with exit 77.
    did_before_resume = f"dec-{active['binding_id']}-before-resume-unsettled"
    pending_before_resume = ctx["make_pending"](
        active,
        did_before_resume,
        direction="BUY",
        decision_day="2026-12-07",
        target_day="2026-12-08",
        decision_ts="2026-12-08T00:55:00Z",
        target_bar="2026-12-08T09:00:00+08:00",
        expires_at="2026-12-09T08:55:00+08:00",
    )
    stores[active["binding_id"]].put_decision_record(
        index_slot_id(active["binding_id"], "2026-12-07", 1), {"decision_id": did_before_resume}
    )
    stores[active["binding_id"]].put_decision_record(did_before_resume + "#intraday-pending", pending_before_resume)
    report_d = probe.check(ctx["bindings"], store_for, now=ctx["now"])
    assert report_d["exit_code"] == 77
    assert report_d["failures"] == []
    assert report_d["waiting"] == ["settlement_pending:" + did_before_resume]
    assert report_d["legacy"] == ["pre_r2_superseded:" + ctx["did_legacy"]]


def test_probe_paused_successor_chain_unaffected_by_resumed_operator_window():
    probe = load_probe("paper-parked-operator-pause")
    _, stores, old, destination, pending = world(reason="market_input_stale")
    # Even if destination carries a recent resumed operator window from an earlier pause,
    # a paused successor chain still checks retired-predecessor decisions (not skipped).
    destination["metadata"]["operator_pause_window"] = {
        "reason_code": "operator_requested_pause",
        "paused_at": "2026-11-30T00:30:00Z",
        "paused_by": "pantheon-dev-admin-test",
        "resumed_at": "2026-11-30T01:10:00Z",
        "resumed_by": "pantheon-dev-admin-test",
    }
    report = probe.check([old, destination], lambda bid: stores[bid], now=parse_ts(NOW))
    assert report["exit_code"] == 0
    assert report["failures"] == []
    assert [row["decision_id"] for row in report["decisions"]] == [pending["decision_id"]]
    # A pre-retirement superseded settlement on a paused successor still fails.
    did = pending["decision_id"]
    stores[old["binding_id"]].put_decision_record(did + "#intraday-settlement", {
        **pending,
        "status": "expired_no_price",
        "reason": "superseded_by_publication",
        "fill": None,
        "expired_at": old["retired_at"],
        "retired_at": old["retired_at"],
        "retired_binding_id": old["binding_id"],
        "replacement_binding_id": destination["binding_id"],
        "target_day": pending["plan"]["target_day"],
    })
    fail_report = probe.check([old, destination], lambda bid: stores[bid], now=parse_ts(NOW))
    assert fail_report["exit_code"] == 1
    assert "pre_retirement_superseded:" + did in fail_report["failures"]


def test_probe_predecessor_non_legacy_rows_and_contract_headers():
    probe_path = Path(__file__).resolve().parents[3] / "acceptance/probes/paper-parked-operator-pause"
    source = probe_path.read_text(encoding="utf-8")
    assert "# acceptance-owner: PAPER-PAUSED-PARKED-RETENTION-20261203" in source
    assert "# acceptance-compose-service: paper-signal-producer" in source
    probe = load_probe("paper-parked-operator-pause")
    assert "resumed_at" in (probe.__doc__ or "")
    assert "target_open_before_retirement" in (probe.__doc__ or "")
    assert "legacy" in (probe.__doc__ or "")

    ctx = _hosted_20261208_pause_chain()
    stores = ctx["stores"]
    pred = ctx["predecessor"]
    pred_store = stores[pred["binding_id"]]

    # Pre-R2 legacy row + post-retirement superseded row + unreconciled expiry row on predecessor chain.
    pred_store.put_decision_record(
        index_slot_id(pred["binding_id"], "2026-11-17", 0), {"decision_id": ctx["did_legacy"]}
    )
    pred_store.put_decision_record(ctx["did_legacy"] + "#intraday-pending", ctx["pending_legacy"])
    pred_store.put_decision_record(ctx["did_legacy"] + "#intraday-settlement", deepcopy(ctx["legacy_settlement"]))

    did_post = f"dec-{pred['binding_id']}-post-retire-superseded"
    pending_post = ctx["make_pending"](
        pred,
        did_post,
        direction="BUY",
        decision_day="2026-11-18",
        target_day="2026-11-19",
        decision_ts="2026-11-18T06:50:00Z",
        target_bar="2026-11-19T09:00:00+08:00",
        expires_at="2026-11-20T08:55:00+08:00",
    )
    pred_store.put_decision_record(index_slot_id(pred["binding_id"], "2026-11-18", 0), {"decision_id": did_post})
    pred_store.put_decision_record(did_post + "#intraday-pending", pending_post)
    pred_store.put_decision_record(did_post + "#intraday-settlement", {
        **pending_post,
        "status": "expired_no_price",
        "reason": "superseded_by_publication",
        "fill": None,
        "expired_at": pred["retired_at"],
        "retired_at": pred["retired_at"],
        "retired_binding_id": pred["binding_id"],
        "replacement_binding_id": pred["replacement_binding_id"],
        "target_day": "2026-11-19",
    })

    did_unreconciled = f"dec-{pred['binding_id']}-unreconciled-expiry"
    pending_unreconciled = ctx["make_pending"](
        pred,
        did_unreconciled,
        direction="HOLD",
        decision_day="2026-11-14",
        target_day="2026-11-17",
        decision_ts="2026-11-14T06:50:00Z",
        target_bar="2026-11-17T09:00:00+08:00",
        expires_at="2026-11-18T08:55:00+08:00",
    )
    pred_store.put_decision_record(
        index_slot_id(pred["binding_id"], "2026-11-14", 0), {"decision_id": did_unreconciled}
    )
    pred_store.put_decision_record(did_unreconciled + "#intraday-pending", pending_unreconciled)
    pred_store.put_decision_record(did_unreconciled + "#intraday-settlement", {
        **pending_unreconciled,
        "status": "expired_no_price",
        "reason": "target_session_not_reconciled_by_expiry",
        "fill": None,
        "expired_at": "2026-11-18T08:55:00+08:00",
    })

    report = probe.check(ctx["bindings"], lambda bid: stores[bid], now=ctx["now"])
    assert report["exit_code"] == 0
    assert report["failures"] == []
    assert report["waiting"] == []
    assert report["legacy"] == ["pre_r2_superseded:" + ctx["did_legacy"]]
    assert {row["decision_id"] for row in report["decisions"]} == {ctx["did_pause"], did_post, did_unreconciled}

    # An active (non-retired) binding with superseded_by_publication without the key must still fail, never legacy.
    active = ctx["active"]
    did_bad_active = f"dec-{active['binding_id']}-bad-superseded"
    pending_bad = ctx["make_pending"](
        active,
        did_bad_active,
        direction="BUY",
        decision_day="2026-12-06",
        target_day="2026-12-07",
        decision_ts="2026-12-06T06:50:00Z",
        target_bar="2026-12-07T09:00:00+08:00",
        expires_at="2026-12-08T08:55:00+08:00",
    )
    stores[active["binding_id"]].put_decision_record(
        index_slot_id(active["binding_id"], "2026-12-06", 0), {"decision_id": did_bad_active}
    )
    stores[active["binding_id"]].put_decision_record(did_bad_active + "#intraday-pending", pending_bad)
    stores[active["binding_id"]].put_decision_record(did_bad_active + "#intraday-settlement", {
        **pending_bad,
        "status": "expired_no_price",
        "reason": "superseded_by_publication",
        "fill": None,
    })
    bad_report = probe.check(ctx["bindings"], lambda bid: stores[bid], now=ctx["now"])
    assert bad_report["exit_code"] == 1
    assert bad_report["failures"] == ["eligible_open_expired:" + did_bad_active]
    assert bad_report["legacy"] == ["pre_r2_superseded:" + ctx["did_legacy"]]


def _legacy_only_chain():
    ctx = _hosted_20261208_pause_chain()
    source, _, current = ctx["bindings"]
    stores = ctx["stores"]
    stores[current["binding_id"]] = InMemoryPendingSignalStore()
    store = stores[source["binding_id"]]
    did = ctx["did_legacy"]
    store.put_decision_record(index_slot_id(source["binding_id"], "2026-11-17", 0), {"decision_id": did})
    store.put_decision_record(did + "#intraday-pending", ctx["pending_legacy"])
    store.put_decision_record(did + "#intraday-settlement", deepcopy(ctx["legacy_settlement"]))
    return ctx, store._decision_records, did


def _check_before_and_during_later_market_pause(ctx):
    probe = load_probe("paper-parked-operator-pause")
    stores = ctx["stores"]
    before = {bid: deepcopy(store._decision_records) for bid, store in stores.items()}
    current = ctx["active"]
    for status in ("active", "paused"):
        if status == "paused":
            current["status"] = status
            current["metadata"]["session_admission"] = {
                "reason_code": "market_input_stale", "observed_at": "2026-12-08T08:00:00Z",
            }
        report = probe.check(ctx["bindings"], stores.__getitem__, now=ctx["now"])
        assert {bid: store._decision_records for bid, store in stores.items()} == before
        yield report


def test_probe_legacy_supersession_survives_later_market_pause():
    ctx, _, did = _legacy_only_chain()
    for report in _check_before_and_during_later_market_pause(ctx):
        assert report == {
            "exit_code": 77, "decisions": [], "waiting": [], "failures": [],
            "legacy": ["pre_r2_superseded:" + did],
        }


@pytest.mark.parametrize("field,value", [
    ("decision_id", "other"),
    ("binding_id", None),
    ("retired_binding_id", "other"),
    ("replacement_binding_id", None),
    ("replacement_binding_id", "latest"),
    ("retired_at", "2026-11-18T07:00:03Z"),
    ("expired_at", None),
    ("expired_at", "2026-11-18T07:00:02"),
    ("expired_at", "2026-11-18T07:00:03Z"),
    ("settled_at", "2026-11-18T07:00:02Z"),
    ("target_day", "2026-11-19"),
    ("target_open_before_retirement", True),
    ("target_open_before_retirement", False),
    ("target_open_before_retirement", None),
    ("release_binding", {}),
    ("fill", {"price": 220}),
])
def test_probe_unproven_supersession_fails_in_both_states(field, value):
    ctx, records, did = _legacy_only_chain()
    if value == "latest":
        value = ctx["active"]["binding_id"]  # Must identify the immediate replacement.
    records[did + "#intraday-settlement"][field] = value
    for report in _check_before_and_during_later_market_pause(ctx):
        assert report["exit_code"] == 1
        assert report["failures"] and not report["legacy"]


@pytest.mark.parametrize("conflict", [
    "marker", "index", "origin", "decision_clock", "cutover", "parent", "rollback", "source_clock", "pause",
])
def test_probe_legacy_requires_consistent_source_and_cutover(conflict):
    ctx, records, did = _legacy_only_chain()
    middle = ctx["bindings"][1]
    pending = records[did + "#intraday-pending"]
    if conflict == "marker":
        records[did + "#intraday-enqueued"] = {}
    elif conflict == "index":
        pending["decision_id"] = "other"
    elif conflict == "origin":
        pending["decision_out"]["binding_id"] = "other"
        records[did + "#intraday-settlement"]["decision_out"]["binding_id"] = "other"
    elif conflict == "decision_clock":
        for record in (pending, records[did + "#intraday-settlement"]):
            record["decision_out"]["timestamp"] = record["plan"]["decision_time"] = "2026-11-18T07:00:03Z"
    elif conflict == "cutover":
        middle["effective_at"] = "2026-11-18T07:00:03Z"
    elif conflict == "parent":
        middle["metadata"]["replacement_parent_binding_id"] = "other"
    elif conflict == "rollback":
        middle["metadata"]["replacement_kind"] = "rollback"
    elif conflict == "source_clock":
        ctx["predecessor"]["effective_at"] = "2026-11-18T00:00:00Z"
    elif conflict == "pause":
        middle["metadata"]["session_admission"] = {
            "reason_code": "market_input_stale", "observed_at": middle["effective_at"],
            "resumed_at": "2026-11-18T07:05:00Z",
        }
    for report in _check_before_and_during_later_market_pause(ctx):
        assert report["exit_code"] == 1
        assert report["failures"] and not report["legacy"]


@pytest.mark.parametrize("cutover", ["2026-11-30T23:40:48+08:00", "2026-12-02T10:00:00Z"])
def test_probe_missing_flag_at_or_after_r2_is_not_legacy(cutover):
    ctx, records, did = _legacy_only_chain()
    source, middle, current = ctx["bindings"]
    source["retired_at"] = middle["effective_at"] = cutover
    middle["retired_at"] = current["effective_at"] = "2026-12-03T10:00:00Z"
    records[did + "#intraday-settlement"].update(retired_at=cutover, expired_at=cutover)
    for report in _check_before_and_during_later_market_pause(ctx):
        assert report["exit_code"] == 1
        assert report["failures"] and not report["legacy"]
