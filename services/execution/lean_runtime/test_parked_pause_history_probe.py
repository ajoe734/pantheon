"""Historical outcomes must be checked at release/expiry, even after another pause."""
from copy import deepcopy

import pytest

from services.execution.lean_runtime.intraday_settlement import parse_ts
from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
from services.execution.lean_runtime.test_paper_parked_operator_pause import (
    NOW, load_probe, resume, world,
)


COVERED = "2026-12-02T00:30:00Z"
BEFORE = "2026-12-02T03:06:23Z"
MARKET = "2026-12-03T03:00:00Z"
CHECK = parse_ts("2026-12-03T04:00:00Z")


def replay(start, *, replacement=True):
    producer, stores, old, destination, pending = world(start, replacement=replacement)
    bindings = [old, destination] if replacement else [old]
    resume(destination)
    producer.tick(bindings, NOW)
    probe = load_probe("paper-parked-operator-pause")

    def check():
        for binding in bindings:
            if binding["binding_id"] not in stores:
                stores[binding["binding_id"]] = InMemoryPendingSignalStore()
        before = {bid: deepcopy(s._decision_records) for bid, s in stores.items()}
        report = probe.check(bindings, stores.__getitem__, now=CHECK)
        assert before == {bid: s._decision_records for bid, s in stores.items()}
        return report

    assert check()["exit_code"] == 0
    destination["status"] = "paused"
    destination["metadata"]["session_admission"] = {
        "reason_code": "market_input_stale", "observed_at": MARKET, "resumed_at": None,
    }
    records = stores[old["binding_id"]]._decision_records
    return check, bindings, records, pending["decision_id"]


def replace_destination(bindings):
    previous = bindings[-1]
    latest = deepcopy(previous)
    latest.update(binding_id="rb-next", effective_at="2026-12-03T02:30:00Z")
    latest["metadata"]["replacement_parent_binding_id"] = previous["binding_id"]
    previous.update(status="retired", retired_at=latest["effective_at"], replacement_binding_id="rb-next")
    previous["metadata"].pop("session_admission")
    bindings.append(latest)
    return previous


@pytest.mark.parametrize("start", [COVERED, BEFORE])
@pytest.mark.parametrize("clock", ["paused_at", "observed_at"])
def test_later_market_pause_preserves_resumed_outcome(start, clock):
    check, bindings, records, did = replay(start)
    admission = bindings[-1]["metadata"]["session_admission"]
    admission[clock] = admission.pop("observed_at")
    if start == COVERED:
        assert records[did + "#intraday-settlement"]["reason"] == "operator_paused"
    else:
        assert records[did + "#intraday-enqueued"]["released_at"] == NOW
    report = check()
    assert report["failures"] == []
    assert report["exit_code"] == 0
    assert [row["decision_id"] for row in report["decisions"]] == [did]


@pytest.mark.parametrize("start,record,field,failure", [
    (COVERED, "#intraday-settlement", "expired_at", "settled_while_paused"),
    (BEFORE, "#intraday-enqueued", "released_at", "paused_enqueued"),
])
@pytest.mark.parametrize("when", ["2026-12-03T01:59:59Z", MARKET, "2026-12-03T11:30:00+08:00"])
def test_both_pauses_reject_events_including_market_boundary(start, record, field, failure, when):
    check, _, records, did = replay(start)
    records[did + record][field] = when
    report = check()
    assert report["exit_code"] == 1
    assert failure + ":" + did in report["failures"]


def test_early_price_is_not_proof_of_early_release():
    check, bindings, records, did = replay(BEFORE)
    bindings[-1]["metadata"]["operator_pause_window"]["paused_at"] = "2026-12-02T11:00:00Z"
    assert check()["exit_code"] == 0
    marker = records[did + "#intraday-enqueued"]
    marker["released_at"] = MARKET
    assert "paused_enqueued:" + did in check()["failures"]
    marker["released_at"] = "2026-12-02T10:30:00Z"
    report = check()
    assert report["exit_code"] == 77 and not report["decisions"]
    del marker["released_at"]
    assert check()["exit_code"] == 1


@pytest.mark.parametrize("start", [COVERED, BEFORE])
def test_historical_destination_survives_another_cutover(start):
    check, bindings, records, did = replay(start)
    replace_destination(bindings)
    latest = bindings[-1]
    assert check()["exit_code"] == 0
    if start == BEFORE:
        records[did + "#intraday-enqueued"]["released_to_binding_id"] = latest["binding_id"]
    else:
        records[did + "#intraday-settlement"]["release_binding"]["binding_id"] = latest["binding_id"]
    assert check()["exit_code"] == 1


@pytest.mark.parametrize("start", [COVERED, BEFORE])
@pytest.mark.parametrize("clock", [None, "bad", "2026-12-03T05:00:00Z"])
def test_missing_invalid_or_future_outcome_clock_fails(start, clock):
    check, _, records, did = replay(start)
    if start == COVERED:
        records[did + "#intraday-settlement"]["expired_at"] = clock
    else:
        records[did + "#intraday-enqueued"]["released_at"] = clock
    assert check()["exit_code"] == 1


@pytest.mark.parametrize("patch", [
    {"observed_at": None, "source_event_time": MARKET},
    {"observed_at": "2026-12-03T01:00:00Z"},
    {"paused_at": "2026-12-03T02:30:00Z"},
    {"resumed_at": "2026-12-03T03:15:00Z"},
])
def test_market_pause_needs_consistent_admission(patch):
    check, bindings, _, _ = replay(BEFORE)
    bindings[-1]["metadata"]["session_admission"].update(patch)
    assert check()["exit_code"] == 1


def test_historical_release_still_needs_official_open_and_origin():
    check, _, records, did = replay(BEFORE)
    marker = records.pop(did + "#intraday-enqueued")
    assert check()["exit_code"] == 77
    records[did + "#intraday-enqueued"] = marker
    fill = records[did + "#intraday-settlement"]["fill"]
    observed = fill["price_observed_at"]
    fill["price_observed_at"] = NOW
    assert check()["exit_code"] == 1
    fill["price_observed_at"] = observed
    marker["decision_origin"]["replacement_binding_id"] = "another-binding"
    assert check()["exit_code"] == 1


def test_later_pause_preserves_operator_expiry_receipt_checks():
    check, _, records, did = replay(COVERED)
    receipt = records.pop(did + "#lifecycle-sent:expired_no_price")
    assert check()["exit_code"] == 77
    records[did + "#lifecycle-sent:expired_no_price"] = dict(receipt, reason_code="wrong")
    assert check()["exit_code"] == 1


@pytest.mark.parametrize("start", [COVERED, BEFORE])
def test_standalone_outcome_before_later_market_pause(start):
    check, _, _, _ = replay(start, replacement=False)
    assert check()["exit_code"] == 0


@pytest.mark.parametrize("marker_present", [False, True])
def test_independent_settlement_in_pause_fails_even_without_enqueue(marker_present):
    check, _, records, did = replay(BEFORE)
    if not marker_present:
        del records[did + "#intraday-enqueued"]
    records[did + "#intraday-settlement"]["settled_at"] = "2026-12-03T01:59:59Z"
    report = check()
    assert report["exit_code"] == 1
    assert "settled_while_paused:" + did in report["failures"]


def test_historical_market_interval_still_applies_after_resume():
    check, bindings, records, did = replay(BEFORE)
    destination = bindings[-1]
    destination["status"] = "active"
    destination["metadata"]["session_admission"]["resumed_at"] = "2026-12-03T03:30:00Z"
    marker = records[did + "#intraday-enqueued"]
    marker["released_at"] = MARKET
    assert "paused_enqueued:" + did in check()["failures"]
    marker["released_at"] = "2026-12-03T03:30:00Z"
    assert check()["exit_code"] == 0


def test_missing_settlement_never_proves_a_valid_hold():
    check, _, records, did = replay(BEFORE)
    del records[did + "#intraday-settlement"]
    assert check()["exit_code"] == 1


def test_historical_destination_pause_cannot_be_hidden_by_new_binding():
    check, bindings, _, did = replay(BEFORE)
    previous = replace_destination(bindings)
    previous["metadata"]["session_admission"] = {"reason_code": "market_input_stale", "observed_at": NOW}
    assert "paused_enqueued:" + did in check()["failures"]


def test_operator_expiry_needs_consistent_frozen_window():
    check, _, records, did = replay(COVERED)
    records[did + "#intraday-settlement"]["operator_pause_window"]["resumed_at"] = MARKET
    assert check()["exit_code"] == 1
