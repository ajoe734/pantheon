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
from services.execution.lean_runtime.test_paper_signal_producer import retirement_r2_case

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
        lambda _: pytest.fail("pending hold must not query runtime execution"), now=parse_ts(NOW), since=since)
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
    assert psp.retirement_acceptance_report(bindings, lambda bid: stores[bid], lambda _: {},
        now=parse_ts(NOW), since=since)["exit_code"] == 1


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
