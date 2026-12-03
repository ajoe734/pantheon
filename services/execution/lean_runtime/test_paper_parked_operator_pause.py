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
    assert producer.settlement_waits[0]["reason"] == "successor_paused"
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
