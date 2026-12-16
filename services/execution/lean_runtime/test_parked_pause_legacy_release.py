"""Enqueue markers written before dbe3117e1 carry no release time.

That writer stored exactly decision_id, enqueued and released_to_binding_id.
The probe may set such a row aside only when the destination binding's own
retirement proves the release predates the release clock. It never dates a
release from the target bar or the price observation.
"""
from copy import deepcopy

import pytest

from services.execution.lean_runtime.intraday_settlement import index_slot_id, parse_ts
from services.execution.lean_runtime.test_paper_parked_operator_pause import (
    NOW, load_probe, resume, world,
)


BEFORE = "2026-12-02T03:06:23Z"  # pause starts after the target open
CHECK = parse_ts("2026-12-04T04:00:00Z")
OLD_KEYS = {"decision_id", "enqueued", "released_to_binding_id"}
# dbe3117e1 author time. The replay releases at NOW, inside this bound.
CLOCK = "2026-12-02T23:11:46Z"
SOURCE_RETIRED = "2026-12-02T10:00:00Z"
RESUMED = "2026-12-02T09:00:00Z"


def released_world(*, replacement=True):
    """Run the real writer, then keep only the fields the old writer stored.

    The operator pause is recorded as resumed before the source cutover, so it
    cannot reach the release window unless a test adds another pause.
    """
    producer, stores, old, destination, pending = world(BEFORE, replacement=replacement)
    bindings = [old, destination] if replacement else [old]
    resume(destination)
    # Replay the release before CLOCK so later cutovers can prove its era.
    released_at = "2026-12-02T12:00:00Z"
    destination["metadata"]["session_admission"]["resumed_at"] = released_at
    destination["metadata"]["operator_pause_window"]["resumed_at"] = released_at
    producer.tick(bindings, released_at)
    destination["metadata"]["session_admission"]["resumed_at"] = RESUMED
    destination["metadata"]["operator_pause_window"]["resumed_at"] = RESUMED
    for binding in bindings:
        if binding["binding_id"] not in stores:
            stores[binding["binding_id"]] = type(stores[old["binding_id"]])()
    records = stores[old["binding_id"]]._decision_records
    did = pending["decision_id"]
    marker = records[did + "#intraday-enqueued"]
    records[did + "#intraday-enqueued"] = {key: marker[key] for key in OLD_KEYS}
    return bindings, stores, records, did


def retire_destination(bindings, at="2026-12-02T20:00:00Z", child="rb-next"):
    """Publish a later forward child so the destination has a closed lifetime."""
    previous = bindings[-1]
    latest = deepcopy(previous)
    latest.update(binding_id=child, effective_at=at, status="active")
    # The successor keeps the operator history that puts the row in the sample.
    latest["metadata"] = {"replacement_kind": "forward",
                          "replacement_parent_binding_id": previous["binding_id"],
                          "operator_pause_window": deepcopy(previous["metadata"]["operator_pause_window"])}
    latest.pop("retired_at", None)
    latest.pop("replacement_binding_id", None)
    previous.update(status="retired", retired_at=at, replacement_binding_id=child)
    bindings.append(latest)
    return previous


def run(bindings, stores, *, probe=None):
    probe = probe or load_probe("paper-parked-operator-pause")
    before = {bid: deepcopy(s._decision_records) for bid, s in stores.items()}
    for binding in bindings:
        if binding["binding_id"] not in stores:
            stores[binding["binding_id"]] = type(next(iter(stores.values())))()
            before[binding["binding_id"]] = {}
    report = probe.check(bindings, stores.__getitem__, now=CHECK)
    assert before == {bid: s._decision_records for bid, s in stores.items()}
    return report


def assert_legacy_only(report, did):
    assert report == {"exit_code": 77, "decisions": [], "failures": [], "waiting": [],
                      "legacy": ["pre_r2_release:" + did]}


def assert_failed(report, code, did):
    assert report["exit_code"] == 1
    assert code + ":" + did in report["failures"]
    assert report["legacy"] == []


@pytest.mark.parametrize("replacement", [False, True])
def test_old_marker_without_closed_destination_waits_for_a_release_clock(replacement):
    bindings, stores, _, did = released_world(replacement=replacement)
    report = run(bindings, stores)
    assert report["failures"] == [] and report["legacy"] == []
    assert report["waiting"] == ["release_time_missing:" + did]
    assert report["exit_code"] == 77
    assert [row["decision_id"] for row in report["decisions"]] == [did]


@pytest.mark.parametrize("retired_at", ["2026-12-02T20:00:00Z", CLOCK])
def test_destination_closed_by_the_clock_start_is_legacy_and_cannot_pass_alone(retired_at):
    bindings, stores, _, did = released_world()
    retire_destination(bindings, retired_at)
    assert_legacy_only(run(bindings, stores), did)


@pytest.mark.parametrize("retired_at", ["2026-12-02T23:11:46.000001Z", "2026-12-03T02:30:00Z"])
def test_destination_closed_after_the_clock_start_proves_no_era(retired_at):
    bindings, stores, _, did = released_world()
    retire_destination(bindings, retired_at)
    report = run(bindings, stores)
    assert report["waiting"] == ["release_time_missing:" + did]
    assert report["exit_code"] == 77 and report["legacy"] == []


def test_old_self_release_is_undecided_when_a_pause_reaches_its_lifetime():
    bindings, stores, _, did = released_world(replacement=False)
    retire_destination(bindings)
    report = run(bindings, stores)
    assert report["waiting"] == ["release_pause_unproven:" + did]
    assert report["exit_code"] == 77 and report["failures"] == report["legacy"] == []


def test_price_observation_and_target_day_never_date_the_release():
    bindings, stores, records, did = released_world()
    settled = records[did + "#intraday-settlement"]
    assert parse_ts(settled["fill"]["price_observed_at"]) < parse_ts(CLOCK)
    assert run(bindings, stores)["waiting"] == ["release_time_missing:" + did]


@pytest.mark.parametrize("extra", [
    {"decision_origin": None}, {"released_at": None}, {"released_at": "bad"},
])
@pytest.mark.parametrize("closed", [False, True])
def test_current_shape_missing_or_bad_release_time_still_fails(extra, closed):
    bindings, stores, records, did = released_world()
    if closed:
        retire_destination(bindings)
    records[did + "#intraday-enqueued"].update(extra)
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("patch", [
    {"released_to_binding_id": "another-binding"},
    {"released_to_binding_id": None},
    {"decision_id": "another-decision"},
    {"enqueued": True},
    {"enqueued": -1},
])
@pytest.mark.parametrize("closed", [False, True])
def test_old_marker_identity_contradictions_fail(patch, closed):
    bindings, stores, records, did = released_world()
    if closed:
        retire_destination(bindings)
    records[did + "#intraday-enqueued"].update(patch)
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


def test_old_marker_pointing_back_at_the_retired_source_fails():
    bindings, stores, records, did = released_world()
    retire_destination(bindings)
    records[did + "#intraday-enqueued"]["released_to_binding_id"] = bindings[0]["binding_id"]
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("record,field,value", [
    ("#intraday-settlement", "binding_id", "another-binding"),
    ("#intraday-settlement", "decision_id", "another-decision"),
    ("#intraday-settlement", "replacement_binding_id", "another-binding"),
    ("#intraday-settlement", "target_day", "2026-12-03"),
    ("#intraday-settlement", "plan", {}),
    ("#intraday-settlement", "decision_out", {}),
    ("#intraday-settlement", "release_binding", {}),
    ("#intraday-settlement", "target_open_before_retirement", False),
    ("#intraday-settlement", "expired_at", "2026-12-02T12:00:00Z"),
    ("#intraday-pending", "binding_id", "another-binding"),
])
def test_old_marker_needs_complete_ownership(record, field, value):
    bindings, stores, records, did = released_world()
    retire_destination(bindings)
    records[did + record][field] = value
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("metadata", [
    {}, {"replacement_kind": "rollback"}, {"replacement_parent_binding_id": "another-binding"},
])
def test_old_marker_needs_forward_lineage(metadata):
    bindings, stores, _, did = released_world()
    retire_destination(bindings)
    edge = bindings[1]["metadata"]
    if not metadata:
        edge.pop("replacement_kind")
    edge.update(metadata)
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("field,value", [
    ("price_observed_at", "2026-12-02T20:30:00Z"),  # after the destination closed
    ("price_observed_at", "2026-12-02T00:00:00Z"),  # before the target open
])
def test_old_marker_contradictory_clocks_fail(field, value):
    bindings, stores, records, did = released_world()
    retire_destination(bindings)
    records[did + "#intraday-settlement"]["fill"][field] = value
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


def test_old_marker_still_needs_the_official_open():
    bindings, stores, records, did = released_world()
    retire_destination(bindings)
    records[did + "#intraday-settlement"]["fill"]["bar_start"] = "2026-12-02T01:05:00Z"
    assert_failed(run(bindings, stores), "official_open", did)


def market_pause(destination, start, end):
    destination["metadata"]["session_admission"] = {
        "reason_code": "market_input_stale", "observed_at": start, "resumed_at": end,
    }


@pytest.mark.parametrize("closed", [False, True])
def test_old_marker_settlement_clock_inside_a_pause_fails(closed):
    bindings, stores, records, did = released_world()
    destination = retire_destination(bindings) if closed else bindings[-1]
    market_pause(destination, "2026-12-02T12:30:00Z", "2026-12-02T13:00:00Z")
    records[did + "#intraday-settlement"]["settled_at"] = "2026-12-02T12:30:00Z"
    assert_failed(run(bindings, stores), "settled_while_paused", did)


def test_old_marker_whose_whole_release_window_was_paused_fails():
    bindings, stores, _, did = released_world()
    destination = retire_destination(bindings)
    # The release can only fall between the source cutover and this destination's end.
    market_pause(destination, SOURCE_RETIRED, "2026-12-02T20:00:00Z")
    assert_failed(run(bindings, stores), "paused_enqueued", did)


@pytest.mark.parametrize("start,end", [
    ("2026-12-02T09:00:00Z", "2026-12-02T10:00:00.000001Z"),  # touches the lower bound
    ("2026-12-02T12:00:00Z", "2026-12-02T13:00:00Z"),  # inside the window
    ("2026-12-02T19:59:59.999999Z", "2026-12-02T20:00:00Z"),  # touches the upper bound
])
def test_old_marker_with_a_partial_pause_stays_undecided(start, end):
    bindings, stores, _, did = released_world()
    destination = retire_destination(bindings)
    market_pause(destination, start, end)
    report = run(bindings, stores)
    assert report["waiting"] == ["release_pause_unproven:" + did]
    assert report["exit_code"] == 77 and report["failures"] == report["legacy"] == []


@pytest.mark.parametrize("start,end", [
    ("2026-12-02T09:00:00Z", SOURCE_RETIRED),
    ("2026-12-02T20:00:00Z", "2026-12-02T21:00:00Z"),
])
def test_pause_outside_the_release_window_does_not_block_legacy(start, end):
    bindings, stores, _, did = released_world()
    destination = retire_destination(bindings)
    market_pause(destination, start, end)
    assert_legacy_only(run(bindings, stores), did)


def cut_over_world():
    """Source cut over at 10:00 to a destination that closes at 20:00."""
    bindings, stores, records, did = released_world()
    destination = retire_destination(bindings)
    destination["effective_at"] = SOURCE_RETIRED
    records[did + "#intraday-settlement"]["release_binding"]["effective_at"] = SOURCE_RETIRED
    return bindings, stores, records, did, destination


@pytest.mark.parametrize("settled_at,legacy", [
    ("2026-12-02T09:30:00Z", False), ("2026-12-02T09:59:59.999999Z", False),
    (SOURCE_RETIRED, True), ("2026-12-02T12:00:00Z", True),
])
def test_settlement_clock_must_reach_the_destination_cutover(settled_at, legacy):
    bindings, stores, records, did, _ = cut_over_world()
    records[did + "#intraday-settlement"]["settled_at"] = settled_at
    report = run(bindings, stores)
    if legacy:
        assert_legacy_only(report, did)
    else:
        assert_failed(report, "invalid_outcome_evidence", did)


def test_old_row_settled_before_cutover_cannot_hide_behind_a_passing_current_row():
    bindings, stores, records, did, destination = cut_over_world()
    current = add_current_sample(stores, records, did, bindings, destination)
    assert run(bindings, stores)["exit_code"] == 0
    records[did + "#intraday-settlement"]["settled_at"] = "2026-12-02T09:30:00Z"
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("settled_at", ["2026-12-02T10:30:00Z", None])
def test_every_cutover_on_the_chain_bounds_the_release(settled_at):
    bindings, stores, records, did, middle = cut_over_world()
    # A second hop before the release: 10:00 source cutover, 11:00 middle cutover.
    final = bindings[-1]
    middle["retired_at"] = final["effective_at"] = "2026-12-02T11:00:00Z"
    retire_destination(bindings, child="rb-third")
    settlement = records[did + "#intraday-settlement"]
    settlement["replacement_binding_id"] = final["binding_id"]
    settlement["release_binding"] = load_probe(
        "paper-parked-operator-pause").PaperSignalProducer._lifecycle_binding(final)
    records[did + "#intraday-enqueued"]["released_to_binding_id"] = final["binding_id"]
    if settled_at:
        settlement["settled_at"] = settled_at
        assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)
    else:
        market_pause(final, "2026-12-02T11:00:00Z", "2026-12-02T20:00:00Z")
        assert_failed(run(bindings, stores), "paused_enqueued", did)


def set_decision_time(records, did, value, *, out=False):
    for name in ("#intraday-pending", "#intraday-settlement"):
        records[did + name]["plan"]["decision_time"] = value
        if out:
            records[did + name]["decision_out"]["timestamp"] = value


# The signal clock stays before the operator resume, so the row remains in scope.
@pytest.mark.parametrize("value,out", [
    ("2026-12-05T07:00:00Z", False), ("2026-12-02T08:00:00Z", True),
])
def test_decision_clock_after_the_target_open_fails(value, out):
    bindings, stores, records, did, _ = cut_over_world()
    set_decision_time(records, did, value, out=out)
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


def test_plan_and_signal_decision_clocks_must_agree():
    bindings, stores, records, did, _ = cut_over_world()
    set_decision_time(records, did, "2026-12-01T06:00:00Z")
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("effective_at,legacy", [
    ("2026-12-01T07:00:00Z", True), ("2026-12-01T08:00:00Z", False),
])
def test_source_must_be_effective_at_the_decision(effective_at, legacy):
    bindings, stores, _, did, _ = cut_over_world()
    bindings[0]["effective_at"] = effective_at
    report = run(bindings, stores)
    if legacy:
        assert_legacy_only(report, did)
    else:
        assert_failed(report, "invalid_outcome_evidence", did)


@pytest.mark.parametrize("market_start,market_end,covered", [
    ("2026-12-02T15:00:00Z", "2026-12-02T20:00:00Z", True),
    ("2026-12-02T15:00:00.000001Z", "2026-12-02T20:00:00Z", False),
    ("2026-12-02T15:00:00Z", "2026-12-02T19:59:59.999999Z", False),
])
def test_adjacent_pauses_covering_the_whole_window_fail(market_start, market_end, covered):
    bindings, stores, _, did, destination = cut_over_world()
    for binding in (destination, bindings[-1]):
        binding["metadata"]["operator_pause_window"].update(
            paused_at=SOURCE_RETIRED, resumed_at="2026-12-02T15:00:00Z")
    market_pause(destination, market_start, market_end)
    report = run(bindings, stores)
    if covered:
        assert_failed(report, "paused_enqueued", did)
    else:
        assert report["waiting"] == ["release_pause_unproven:" + did]
        assert report["exit_code"] == 77 and report["failures"] == report["legacy"] == []


def add_sample(stores, records, did, bid, suffix):
    """A second decision with its own identity on the same source queue."""
    new_did = did + suffix
    for name in ("#intraday-pending", "#intraday-settlement", "#intraday-enqueued",
                 "#journey", "#lifecycle-sent:expired_no_price"):
        if did + name not in records:
            continue
        record = deepcopy(records[did + name])
        record["decision_id"] = new_did
        if "decision_out" in record:
            record["decision_out"]["decision_id"] = new_did
            record["decision_out"]["metadata"]["decision_id"] = new_did
        records[new_did + name] = record
    records[index_slot_id(bid, "2026-12-01", 1)] = {"decision_id": new_did}
    return new_did


@pytest.mark.parametrize("released_at,code", [
    ("2026-12-02T12:00:00Z", 0), ("2026-12-02T14:00:00Z", 1),
])
def test_mixed_old_and_current_markers_keep_the_judgeable_sample(released_at, code):
    bindings, stores, records, did = released_world()
    destination = retire_destination(bindings)
    market_pause(destination, "2026-12-02T14:00:00Z", "2026-12-02T15:00:00Z")
    current = add_sample(stores, records, did, bindings[0]["binding_id"], "-current")
    marker = records[current + "#intraday-enqueued"]
    marker.update(released_at=released_at, decision_origin=writer_origin(
        records[current + "#intraday-pending"], bindings, destination))
    # The old row's window contains this pause, so it must remain undecided.
    report = run(bindings, stores)
    assert report["waiting"] == ["release_pause_unproven:" + did]
    assert current in [row["decision_id"] for row in report["decisions"]]
    assert report["failures"] == ([] if code == 0 else ["paused_enqueued:" + current])
    assert report["exit_code"] == (77 if code == 0 else 1)
    destination["metadata"]["session_admission"] = {"reason_code": None, "resumed_at": None}
    market_pause(destination, "2026-12-02T20:00:00Z", "2026-12-02T21:00:00Z")
    marker["released_at"] = "2026-12-02T12:00:00Z"
    report = run(bindings, stores)
    assert report["exit_code"] == 0
    assert report["legacy"] == ["pre_r2_release:" + did]
    assert [row["decision_id"] for row in report["decisions"]] == [current]


def test_empty_sample_is_not_a_pass():
    bindings, stores, records, _ = released_world()
    records.clear()
    assert run(bindings, stores) == {"exit_code": 77, "decisions": [], "failures": [],
                                     "waiting": [], "legacy": []}


def writer_origin(pending, bindings, destination):
    """The decision_origin shape settle_pending_intraday stamps on a current marker."""
    source, out = bindings[0], pending["decision_out"]
    return {"binding_id": source["binding_id"], "replacement_binding_id": destination["binding_id"],
            "artifact_id": source["artifact_id"], "artifact_version": source["artifact_version"],
            "artifact_checksum": out["metadata"].get("artifact_checksum"),
            "retired_at": source["retired_at"], "decision_time": out["timestamp"]}


def add_current_sample(stores, records, did, bindings, destination):
    """A current-shape decision that passes on its own."""
    current = add_sample(stores, records, did, bindings[0]["binding_id"], "-current")
    records[current + "#intraday-enqueued"].update(
        released_at="2026-12-02T12:00:00Z", decision_origin=writer_origin(
            records[current + "#intraday-pending"], bindings, destination))
    return current


@pytest.mark.parametrize("field,value", [
    ("reason", "operator_paused"),
    ("reason", "target_session_not_reconciled_by_expiry"),
    ("operator_pause_window", {"reason_code": "operator_requested_pause"}),
    ("hold_reason", "another-hold"),
    ("expired_at", "2026-12-02T12:00:00Z"),
])
@pytest.mark.parametrize("shape", ["old", "current", "no_marker"])
@pytest.mark.parametrize("mixed", [False, True])
def test_expiry_evidence_on_a_fill_fails_that_row(field, value, shape, mixed):
    bindings, stores, records, did, destination = cut_over_world()
    if mixed:
        current = add_current_sample(stores, records, did, bindings, destination)
        assert run(bindings, stores)["exit_code"] == 0
    records[did + "#intraday-settlement"][field] = value
    if shape == "current":
        records[did + "#intraday-enqueued"].update(
            released_at="2026-12-02T12:00:00Z", decision_origin=None)
    elif shape == "no_marker":
        del records[did + "#intraday-enqueued"]
    report = run(bindings, stores)
    assert_failed(report, "invalid_outcome_evidence", did)
    assert report["failures"] == ["invalid_outcome_evidence:" + did]
    assert report["waiting"] == []
    if mixed:
        assert current in [row["decision_id"] for row in report["decisions"]]


@pytest.mark.parametrize("effective_at,retired_at,legacy", [
    ("2026-12-02T10:00:00Z", "2026-12-02T11:00:00Z", True),
    ("2026-12-02T10:00:00Z", "2026-12-02T10:00:00Z", True),  # empty but not contradictory
    ("2026-12-02T10:00:00Z", "2026-12-02T09:30:00Z", False),
    ("2026-12-02T11:30:00Z", "2026-12-02T11:00:00Z", False),  # retired before effective
    (None, "2026-12-02T09:30:00Z", False),  # retired before the previous cutover
])
def test_every_intermediate_binding_needs_a_possible_lifetime(effective_at, retired_at, legacy):
    bindings, stores, records, did, middle = cut_over_world()
    final = bindings[-1]
    middle["retired_at"] = final["effective_at"] = retired_at
    if effective_at is None:
        middle.pop("effective_at")
    else:
        middle["effective_at"] = effective_at
    retire_destination(bindings, child="rb-third")
    settlement = records[did + "#intraday-settlement"]
    settlement["replacement_binding_id"] = final["binding_id"]
    settlement["release_binding"] = load_probe(
        "paper-parked-operator-pause").PaperSignalProducer._lifecycle_binding(final)
    records[did + "#intraday-enqueued"]["released_to_binding_id"] = final["binding_id"]
    report = run(bindings, stores)
    if legacy:
        assert_legacy_only(report, did)
    else:
        assert_failed(report, "invalid_outcome_evidence", did)


def set_owner(records, did, field, value, *, copies):
    """Edit the frozen decision in both records so they still agree with each other."""
    for name in ("#intraday-pending", "#intraday-settlement"):
        out = records[did + name]["decision_out"]
        for part in copies:
            target = out if part == "out" else out.setdefault("metadata", {})
            if value is None:
                target.pop(field, None)
            else:
                target[field] = value


@pytest.mark.parametrize("field,value,copies", [
    (field, "another-owner", copies)
    for field in ("tenant_id", "runtime_id", "capital_pool_id", "persona_id")
    for copies in (("out",), ("metadata",), ("out", "metadata"))
] + [(field, None, ("out",)) for field in ("tenant_id", "runtime_id", "capital_pool_id")])
@pytest.mark.parametrize("mixed", [False, True])
def test_old_decision_must_belong_to_the_source_binding(field, value, copies, mixed):
    bindings, stores, records, did, destination = cut_over_world()
    if mixed:
        current = add_current_sample(stores, records, did, bindings, destination)
        assert run(bindings, stores)["exit_code"] == 0
    set_owner(records, did, field, value, copies=copies)
    report = run(bindings, stores)
    assert_failed(report, "invalid_outcome_evidence", did)
    assert report["failures"] == ["invalid_outcome_evidence:" + did]
    if mixed:
        assert current in [row["decision_id"] for row in report["decisions"]]


def test_source_tenant_recorded_only_in_binding_metadata_still_proves_ownership():
    bindings, stores, _, did, _ = cut_over_world()
    source = bindings[0]
    tenant = source.pop("tenant_id")
    source.setdefault("metadata", {})["tenant_id"] = tenant
    for binding in bindings[1:]:
        binding.pop("tenant_id")
        binding["metadata"]["tenant_id"] = tenant
    records = stores[source["binding_id"]]._decision_records
    records[did + "#intraday-settlement"]["release_binding"].pop("tenant_id")
    assert_legacy_only(run(bindings, stores), did)


@pytest.mark.parametrize("pause_start,covered", [
    ("2026-12-01T07:00:00Z", True), ("2026-12-01T07:00:00.000001Z", False),
])
def test_decision_clock_bounds_the_release_from_below(pause_start, covered):
    bindings, stores, _, did = released_world(replacement=False)
    source = retire_destination(bindings)
    source["effective_at"] = "2026-11-30T07:00:00Z"
    source["metadata"].pop("operator_pause_window")
    market_pause(source, pause_start, "2026-12-02T20:00:00Z")
    bindings[-1]["metadata"]["operator_pause_window"].update(
        paused_at="2026-12-03T03:00:00Z", resumed_at="2026-12-03T04:00:00Z")
    report = run(bindings, stores)
    if covered:
        assert_failed(report, "paused_enqueued", did)
    else:
        assert report["waiting"] == ["release_pause_unproven:" + did]
        assert report["exit_code"] == 77 and report["failures"] == report["legacy"] == []


def edit_decision(records, did, edit):
    """Apply one edit to both frozen copies so they still agree with each other."""
    for name in ("#intraday-pending", "#intraday-settlement"):
        edit(records[did + name])


def assert_only_row_failed(bindings, stores, records, did, destination, edit, mixed):
    if mixed:
        current = add_current_sample(stores, records, did, bindings, destination)
        assert run(bindings, stores)["exit_code"] == 0
    edit_decision(records, did, edit)
    report = run(bindings, stores)
    assert_failed(report, "invalid_outcome_evidence", did)
    assert report["failures"] == ["invalid_outcome_evidence:" + did]
    assert report["waiting"] == []
    if mixed:
        assert current in [row["decision_id"] for row in report["decisions"]]


@pytest.mark.parametrize("part,field,value", [
    ("out", "strategy_id", "another-strategy"),
    ("out", "strategy_id", None),
    ("metadata", "strategy_id", "another-strategy"),
    ("metadata", "persona_capital_binding_id", "another-pcb"),
    ("metadata", "persona_capital_binding_id", None),
    ("out", "persona_capital_binding_id", "another-pcb"),
    ("metadata", "artifact_id", "another-artifact"),
    ("metadata", "artifact_id", None),
    ("out", "artifact_id", "another-artifact"),
    ("metadata", "artifact_version", "9.9.9"),
    ("metadata", "artifact_version", None),
    ("metadata", "artifact_registry_id", "another-artifact"),
    ("metadata", "sponsor_persona_id", "another-sponsor"),
    ("out", "environment", "live"),
    ("metadata", "environment", "live"),
])
@pytest.mark.parametrize("mixed", [False, True])
def test_old_decision_identity_must_match_the_source(part, field, value, mixed):
    bindings, stores, records, did, destination = cut_over_world()
    bindings[0]["sponsor_persona_id"] = "persona-sponsor"

    def edit(record):
        target = record["decision_out"]
        if part == "metadata":
            target = target["metadata"]
        if value is None:
            target.pop(field)
        else:
            target[field] = value

    assert_only_row_failed(bindings, stores, records, did, destination, edit, mixed)


@pytest.mark.parametrize("field", ["strategy_id", "artifact_id", "artifact_version"])
def test_source_without_the_stamped_identity_proves_nothing(field):
    bindings, stores, _, did, _ = cut_over_world()
    bindings[0].pop(field)
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("pinned,legacy", [
    ("sha256:ABC", True), ("abc", True), ("sha256:def", False),
])
def test_pinned_source_checksum_bounds_the_decision_artifact(pinned, legacy):
    bindings, stores, records, did, _ = cut_over_world()
    bindings[0]["artifact_checksum"] = pinned
    edit_decision(records, did, lambda record: record["decision_out"]["metadata"].update(
        artifact_checksum="sha256:abc"))
    report = run(bindings, stores)
    if legacy:
        assert_legacy_only(report, did)
    else:
        assert_failed(report, "invalid_outcome_evidence", did)


@pytest.mark.parametrize("key,value", [
    ("metadata", ["bad"]), ("metadata", "bad"), ("metadata", 1), ("metadata", []),
    ("metadata", None), ("decision_out", ["bad"]), ("decision_out", "bad"),
])
@pytest.mark.parametrize("mixed", [False, True])
def test_malformed_decision_fails_only_its_own_row(key, value, mixed):
    bindings, stores, records, did, destination = cut_over_world()

    def edit(record):
        if key == "metadata":
            record["decision_out"]["metadata"] = value
        else:
            record["decision_out"] = value

    assert_only_row_failed(bindings, stores, records, did, destination, edit, mixed)


@pytest.mark.parametrize("field,value", [
    ("symbol", "2330.TWSE"), ("direction", "SHORT"), ("settlement_mode", "live"),
])
@pytest.mark.parametrize("records_edited", [
    ("#intraday-settlement",), ("#intraday-pending",), ("#intraday-pending", "#intraday-settlement"),
])
@pytest.mark.parametrize("mixed", [False, True])
def test_settlement_must_describe_the_parked_decision(field, value, records_edited, mixed):
    bindings, stores, records, did, destination = cut_over_world()
    if mixed:
        current = add_current_sample(stores, records, did, bindings, destination)
        assert run(bindings, stores)["exit_code"] == 0
    for name in records_edited:
        records[did + name][field] = value
    report = run(bindings, stores)
    assert_failed(report, "invalid_outcome_evidence", did)
    assert report["failures"] == ["invalid_outcome_evidence:" + did]
    if mixed:
        assert current in [row["decision_id"] for row in report["decisions"]]


@pytest.mark.parametrize("field,value", [("settlement_mode", "live"), ("is_live_fill_evidence", True)])
def test_fill_cannot_claim_live_evidence(field, value):
    bindings, stores, records, did, _ = cut_over_world()
    records[did + "#intraday-settlement"]["fill"][field] = value
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


def current_world(replacement):
    """The unmodified current writer: resume the pause and tick once."""
    producer, stores, old, destination, pending = world(BEFORE, replacement=replacement)
    bindings = [old, destination] if replacement else [old]
    resume(destination)
    producer.tick(bindings, NOW)
    for binding in bindings:
        stores.setdefault(binding["binding_id"], type(stores[old["binding_id"]])())
    records = stores[old["binding_id"]]._decision_records
    return bindings, stores, records, pending["decision_id"]


@pytest.mark.parametrize("patch", [
    {"artifact_id": "another-artifact"}, {"artifact_id": None},
    {"artifact_version": "9.9.9"}, {"artifact_version": None},
    {"artifact_checksum": "sha256:another"},
])
@pytest.mark.parametrize("replacement", [False, True])
def test_current_marker_origin_must_match_the_source_artifact(patch, replacement):
    bindings, stores, records, did = current_world(replacement)
    assert run(bindings, stores)["exit_code"] == 0
    records[did + "#intraday-enqueued"]["decision_origin"].update(patch)
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("field,value", [
    ("enqueued", -1), ("enqueued", True), ("enqueued", "1"), ("enqueued", None),
    ("decision_origin", ["bad"]), ("decision_origin", "bad"), ("decision_origin", []),
])
@pytest.mark.parametrize("replacement", [False, True])
def test_current_marker_count_and_origin_shape_are_checked(field, value, replacement):
    bindings, stores, records, did = current_world(replacement)
    assert run(bindings, stores)["exit_code"] == 0
    records[did + "#intraday-enqueued"][field] = value
    report = run(bindings, stores)
    assert_failed(report, "invalid_outcome_evidence", did)
    assert report["failures"] == ["invalid_outcome_evidence:" + did]


def break_timestamp(records, did):
    edit_decision(records, did, lambda record: record["decision_out"].update(timestamp="bad"))


@pytest.mark.parametrize("damage", [
    break_timestamp,
    lambda records, did: records[did + "#intraday-enqueued"].update(
        released_at="2026-12-02T12:00:00Z", decision_origin=["bad"]),
    lambda records, did: records[did + "#intraday-pending"].pop("plan"),
    lambda records, did: records[did + "#intraday-pending"].update(plan="bad"),
    lambda records, did: records.update({did + "#intraday-pending": ["bad"]}),
    lambda records, did: records.update({did + "#intraday-settlement": "bad"}),
    lambda records, did: records[did + "#intraday-settlement"].update(fill="bad"),
    lambda records, did: records.update({did + "#intraday-enqueued": ["bad"]}),
], ids=["timestamp", "origin", "no-plan", "plan", "pending", "settlement", "fill", "marker"])
@pytest.mark.parametrize("mixed", [False, True])
def test_unreadable_row_is_reported_and_the_others_are_kept(damage, mixed):
    bindings, stores, records, did, destination = cut_over_world()
    if mixed:
        current = add_current_sample(stores, records, did, bindings, destination)
        assert run(bindings, stores)["exit_code"] == 0
    damage(records, did)
    report = run(bindings, stores)
    assert_failed(report, "invalid_outcome_evidence", did)
    assert report["failures"] == ["invalid_outcome_evidence:" + did]
    if mixed:
        assert current in [row["decision_id"] for row in report["decisions"]]


@pytest.mark.parametrize("reason_code,legacy", [
    ("close_leg", True), ("long_cash", False), (None, False),
])
def test_direction_may_differ_from_the_signal_only_for_a_closing_leg(reason_code, legacy):
    bindings, stores, records, did, _ = cut_over_world()

    def edit(record):
        out = record["decision_out"]
        out["direction"] = "SHORT"
        if reason_code is None:
            out["metadata"].pop("expression_decision")
        else:
            out["metadata"]["expression_decision"]["reason_code"] = reason_code

    edit_decision(records, did, edit)
    if legacy:
        assert_legacy_only(run(bindings, stores), did)
    else:
        assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("field,value", [("symbol", "2330.TWSE"), ("direction", "SHORT")])
def test_pending_and_settlement_agreeing_cannot_replace_the_signal(field, value):
    bindings, stores, records, did, _ = cut_over_world()
    edit_decision(records, did, lambda record: record.update({field: value}))
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("part", ["out", "metadata"])
@pytest.mark.parametrize("field", ["decision_id", "binding_id", "tenant_id", "runtime_id", "capital_pool_id"])
@pytest.mark.parametrize("replacement", [False, True])
def test_current_row_cannot_agree_on_another_decision_or_source(part, field, replacement):
    bindings, stores, records, did = current_world(replacement)
    assert run(bindings, stores)["exit_code"] == 0

    def edit(record):
        out = record["decision_out"]
        (out if part == "out" else out["metadata"])[field] = "other"

    edit_decision(records, did, edit)
    report = run(bindings, stores)
    assert_failed(report, "invalid_outcome_evidence", did)
    assert report["failures"] == ["invalid_outcome_evidence:" + did]


@pytest.mark.parametrize("field", ["decision_id", "binding_id"])
@pytest.mark.parametrize("mixed", [False, True])
def test_old_row_recorded_metadata_identity_must_match(field, mixed):
    bindings, stores, records, did, destination = cut_over_world()
    assert_only_row_failed(bindings, stores, records, did, destination,
        lambda record: record["decision_out"]["metadata"].update({field: "other"}), mixed)


def test_unreleased_settlement_still_needs_the_original_decision():
    bindings, stores, records, did, _ = cut_over_world()
    del records[did + "#intraday-enqueued"]
    edit_decision(records, did, lambda record: record["decision_out"].update(decision_id="other"))
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("retired_at", ["bad", SOURCE_RETIRED, "", "missing"])
@pytest.mark.parametrize("mixed", [False, True])
def test_self_release_origin_cannot_claim_a_retirement(retired_at, mixed):
    bindings, stores, records, did = current_world(False)
    if mixed:
        current = add_sample(stores, records, did, bindings[0]["binding_id"], "-current")
    assert run(bindings, stores)["exit_code"] == 0
    origin = records[did + "#intraday-enqueued"]["decision_origin"] = deepcopy(
        records[did + "#intraday-enqueued"]["decision_origin"])
    if retired_at == "missing":
        del origin["retired_at"]
    else:
        origin["retired_at"] = retired_at
    report = run(bindings, stores)
    assert_failed(report, "invalid_outcome_evidence", did)
    assert report["failures"] == ["invalid_outcome_evidence:" + did]
    if mixed:
        assert current in [row["decision_id"] for row in report["decisions"]]


# Each edit leaves the settled receipts alone and contradicts only the hop to the destination.
HOP_DEFECTS = {
    "rollback_parent": lambda bindings, child: child.update(
        rollback_parent=bindings[0]["binding_id"], rollback_action_type="replace"),
    **{"metadata_" + field: lambda bindings, child, field=field: child["metadata"].update({field: "other"})
       for field in ("tenant_id", "persona_id", "runtime_id", "capital_pool_id")},
    "other_parent": lambda bindings, child: child["metadata"].update(replacement_parent_binding_id="other"),
    "rollback_kind": lambda bindings, child: child["metadata"].update(replacement_kind="rollback"),
    "forked_parent": lambda bindings, child: bindings.append(
        {**deepcopy(child), "binding_id": "rb-fork", "status": "retired",
         "retired_at": child["effective_at"], "replacement_binding_id": None}),
}


@pytest.mark.parametrize("defect", HOP_DEFECTS.values(), ids=HOP_DEFECTS)
@pytest.mark.parametrize("shape", ["old", "current", "no_marker", "mixed"])
def test_both_settled_receipts_verify_the_hop_to_the_destination(defect, shape):
    if shape == "current":
        bindings, stores, records, did = current_world(True)
        dids = [did]
    else:
        bindings, stores, records, did, destination = cut_over_world()
        dids = [did]
        if shape == "mixed":
            dids.append(add_current_sample(stores, records, did, bindings, destination))
        elif shape == "no_marker":
            del records[did + "#intraday-enqueued"]
            records[did + "#intraday-settlement"]["settled_at"] = "2026-12-02T12:00:00Z"
    bindings[0]["effective_at"] = "2026-12-01T00:00:00Z"
    assert run(bindings, stores)["failures"] == []
    defect(bindings, bindings[1])
    report = run(bindings, stores)
    assert_failed(report, "invalid_outcome_evidence", did)
    assert report["failures"] == ["invalid_outcome_evidence:" + row for row in dids]


def two_hop_world():
    """The old row is released two cutovers on; a current row was released after the first."""
    bindings, stores, records, did, middle = cut_over_world()
    current = add_current_sample(stores, records, did, bindings, middle)
    records[current + "#intraday-enqueued"]["released_at"] = "2026-12-02T10:30:00Z"
    final = bindings[-1]
    middle["retired_at"] = final["effective_at"] = "2026-12-02T11:00:00Z"
    retire_destination(bindings, child="rb-third")
    settlement = records[did + "#intraday-settlement"]
    settlement["replacement_binding_id"] = final["binding_id"]
    settlement["release_binding"] = load_probe(
        "paper-parked-operator-pause").PaperSignalProducer._lifecycle_binding(final)
    records[did + "#intraday-enqueued"]["released_to_binding_id"] = final["binding_id"]
    return bindings, stores, records, did, current


@pytest.mark.parametrize("defect", HOP_DEFECTS.values(), ids=HOP_DEFECTS)
@pytest.mark.parametrize("receipt", ["old", "current"])
def test_a_contradiction_on_a_later_hop_keeps_the_earlier_row(defect, receipt):
    bindings, stores, records, did, current = two_hop_world()
    if receipt == "current":
        records[did + "#intraday-enqueued"].update(released_at="2026-12-02T12:00:00Z",
            decision_origin=writer_origin(records[did + "#intraday-pending"], bindings, bindings[2]))
    assert run(bindings, stores)["failures"] == []
    defect(bindings, bindings[2])
    report = run(bindings, stores)
    assert_failed(report, "invalid_outcome_evidence", did)
    assert report["failures"] == ["invalid_outcome_evidence:" + did]
    assert current in [row["decision_id"] for row in report["decisions"]]


@pytest.mark.parametrize("patch", [
    {"effective_at": "2026-12-02T12:30:00Z"},  # retired before it took effect
    {"retired_at": "2026-12-02T09:30:00Z"},  # retired before the previous cutover
])
def test_current_receipt_needs_a_possible_lifetime_on_every_hop(patch):
    bindings, stores, records, did, _ = two_hop_world()
    records[did + "#intraday-enqueued"].update(released_at="2026-12-02T12:00:00Z",
        decision_origin=writer_origin(records[did + "#intraday-pending"], bindings, bindings[2]))
    assert run(bindings, stores)["exit_code"] == 0
    bindings[1].update(patch)
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


def settled_rows(shape):
    """A cut-over row in each settled shape, alone or with a passing current row."""
    bindings, stores, records, did, destination = cut_over_world()
    bindings[0]["effective_at"] = "2026-12-01T00:00:00Z"
    other = None
    if shape.startswith("mixed"):
        other = add_current_sample(stores, records, did, bindings, destination)
        if shape == "mixed_current":  # damage the current row and keep the legacy one
            did, other = other, did
    elif shape == "current":
        records[did + "#intraday-enqueued"].update(
            released_at="2026-12-02T12:00:00Z", decision_origin=writer_origin(
                records[did + "#intraday-pending"], bindings, destination))
    elif shape == "no_marker":
        del records[did + "#intraday-enqueued"]
    assert run(bindings, stores)["failures"] == []
    return bindings, stores, records, did, other


SETTLED_SHAPES = ["old", "current", "no_marker", "mixed_old", "mixed_current"]


def assert_one_row_rejected(bindings, stores, did, other):
    report = run(bindings, stores)
    assert report["exit_code"] == 1
    assert report["failures"] == ["invalid_outcome_evidence:" + did]
    kept = [row["decision_id"] for row in report["decisions"]] + [
        item.split(":", 1)[1] for item in report["legacy"]]
    assert "pre_r2_release:" + did not in report["legacy"]
    assert other is None or other in kept


def fill_patch(**values):
    return lambda fill: fill.update(values)


@pytest.mark.parametrize("damage", [
    lambda fill: fill.pop("price"),
    *[fill_patch(price=value) for value in (
        -1, 0, True, None, "100", float("nan"), float("inf"), float("-inf"))],
    lambda fill: fill.pop("execution_latency_claim"),
    fill_patch(execution_latency_claim=1),
    fill_patch(unwritten_key=1),
], ids=["no-price", "negative", "zero", "bool", "null", "text", "nan", "inf", "-inf",
        "no-latency-claim", "latency-claim", "extra-key"])
@pytest.mark.parametrize("shape", SETTLED_SHAPES)
def test_settled_fill_must_be_the_one_the_writer_wrote(damage, shape):
    bindings, stores, records, did, other = settled_rows(shape)
    damage(records[did + "#intraday-settlement"]["fill"])
    assert_one_row_rejected(bindings, stores, did, other)


@pytest.mark.parametrize("shape", SETTLED_SHAPES)
def test_settled_row_without_a_fill_fails(shape):
    bindings, stores, records, did, other = settled_rows(shape)
    records[did + "#intraday-settlement"]["fill"] = None
    assert_one_row_rejected(bindings, stores, did, other)


def rewrite_row(records, did, *, plan=None, decided=None):
    """Change every copy consistently so that only the named fact is contradictory."""
    for name in ("#intraday-pending", "#intraday-settlement"):
        records[did + name] = deepcopy(records[did + name])
        records[did + name]["plan"].update(plan or {})
        if decided:
            records[did + name]["plan"]["decision_time"] = decided
            records[did + name]["decision_out"]["timestamp"] = decided
    if "target_day" in records[did + "#intraday-settlement"]:
        records[did + "#intraday-settlement"]["target_day"] = (
            records[did + "#intraday-settlement"]["plan"]["target_day"])
    origin = (records.get(did + "#intraday-enqueued") or {}).get("decision_origin")
    if decided and origin:
        records[did + "#intraday-enqueued"]["decision_origin"] = {**origin, "decision_time": decided}


@pytest.mark.parametrize("edit", [
    {"plan": {"target_day": "2026-12-03"}},
    {"plan": {"target_day": "20261202"}},  # same date, but settle() matches no bar to it
    {"plan": {"target_day": "2026-W49-3"}},
    {"plan": {"decision_time": "2026-12-03T03:00:00Z"}},  # after any release
    {"plan": {"decision_time": "2026-12-01T06:00:00Z"}},  # not the signal clock
    {"decided": "2026-12-02T08:00:00Z"},  # after the target open
    {"decided": "2026-11-30T07:00:00Z"},  # before the source took effect
    {"plan": {"execution_target_bar_start": "2026-12-02T00:59:00Z"}},  # not the session open
], ids=["target-day", "compact-day", "week-day", "late-plan-clock", "plan-clock", "after-open", "before-source", "open"])
@pytest.mark.parametrize("shape", SETTLED_SHAPES)
def test_every_settled_shape_checks_target_day_and_decision_clock(edit, shape):
    bindings, stores, records, did, other = settled_rows(shape)
    rewrite_row(records, did, **edit)
    assert_one_row_rejected(bindings, stores, did, other)


@pytest.mark.parametrize("observed,valid", [
    ("2026-12-02T05:30:00Z", True), ("2026-12-02T05:29:59.999999Z", False),
])
@pytest.mark.parametrize("shape", SETTLED_SHAPES)
def test_price_cannot_be_observed_before_the_session_closed(observed, valid, shape):
    bindings, stores, records, did, other = settled_rows(shape)
    records[did + "#intraday-settlement"]["fill"]["price_observed_at"] = observed
    if valid:
        assert run(bindings, stores)["failures"] == []
    else:
        assert_one_row_rejected(bindings, stores, did, other)


@pytest.mark.parametrize("edit", [
    {"plan": {"decision_time": "2026-12-03T03:00:00Z"}},
    {"plan": {"target_day": "2026-12-03"}},
])
@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
def test_real_current_writer_row_cannot_contradict_its_decision(edit, replacement, mixed):
    bindings, stores, records, did = current_world(replacement)
    other = add_sample(stores, records, did, bindings[0]["binding_id"], "-current") if mixed else None
    assert run(bindings, stores)["exit_code"] == 0
    rewrite_row(records, did, **edit)
    assert_one_row_rejected(bindings, stores, did, other)


def resumed_sample(writer):
    """A passing row beside one that fails as paused_enqueued, and the resume clock."""
    if writer == "released":
        bindings, stores, records, did, destination = cut_over_world()
        other = add_current_sample(stores, records, did, bindings, destination)
        resumed = RESUMED
    else:
        bindings, stores, records, did = current_world(writer == "replacement")
        other = add_sample(stores, records, did, bindings[0]["binding_id"], "-current")
        resumed = NOW
    return bindings, stores, records, did, other, resumed


@pytest.mark.parametrize("copies", ["signal", "pending", "all"])
@pytest.mark.parametrize("writer", ["released", "replacement", "standalone"])
def test_signal_clock_alone_cannot_drop_a_row_as_post_resume(writer, copies):
    bindings, stores, records, did, other, resumed = resumed_sample(writer)
    if writer != "released":
        records[did + "#intraday-enqueued"]["released_at"] = "2026-12-03T01:59:59Z"
        assert run(bindings, stores)["failures"] == ["paused_enqueued:" + did]
    if copies == "all":
        rewrite_row(records, did, decided=resumed)
    else:
        record = records[did + "#intraday-pending"] = deepcopy(records[did + "#intraday-pending"])
        record["decision_out"]["timestamp"] = resumed
        if copies == "pending":
            record["plan"]["decision_time"] = resumed
    assert_one_row_rejected(bindings, stores, did, other)


@pytest.mark.parametrize("resumed", ["2026-12-01T06:59:59.999999Z", "2026-12-01T07:00:00Z"])
@pytest.mark.parametrize("settled", [False, True])
@pytest.mark.parametrize("replacement", [False, True])
def test_consistent_post_resume_trade_is_still_excluded(replacement, settled, resumed):
    bindings, stores, records, did = current_world(replacement)
    bindings[-1]["metadata"]["operator_pause_window"].update(
        paused_at="2026-12-01T00:00:00Z", resumed_at=resumed)
    if not settled:
        del records[did + "#intraday-settlement"], records[did + "#intraday-enqueued"]
    assert run(bindings, stores) == {"exit_code": 77, "decisions": [], "failures": [],
                                     "waiting": [], "legacy": []}


@pytest.mark.parametrize("record,path,value", [
    ("#intraday-pending", ("plan", "target_day"), "20261202"),
    ("#intraday-pending", ("plan", "target_day"), "2026-12-03"),
    ("#intraday-pending", ("plan", "execution_target_bar_start"), "2026-12-02T00:59:00Z"),
    ("#intraday-pending", ("plan", "decision_time"), "2026-12-01T06:00:00Z"),
    ("#intraday-settlement", ("decision_out", "timestamp"), "2026-12-01T06:00:00Z"),
    ("#intraday-settlement", ("plan", "decision_time"), "2026-12-01T06:00:00Z"),
    ("#intraday-settlement", ("target_day",), "2026-12-03"),
    ("#intraday-settlement", ("fill", "price_observed_at"), "2026-12-02T05:29:59.999999Z"),
])
def test_post_resume_exclusion_needs_compatible_clocks(record, path, value):
    bindings, stores, records, did = current_world(True)
    bindings[-1]["metadata"]["operator_pause_window"].update(
        paused_at="2026-12-01T00:00:00Z", resumed_at="2026-12-01T07:00:00Z")
    target = records[did + record] = deepcopy(records[did + record])
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    report = run(bindings, stores)
    assert report["exit_code"] == 1
    assert report["failures"] == ["invalid_outcome_evidence:" + did]


# The parked writer stores pending_settlement with a null fill and never rewrites it.
PENDING_DEFECTS = {
    "status": {"status": "expired_no_price"}, "no_status": {"status": None},
    "fill": {"fill": {"price": -1}}, "empty_fill": {"fill": {}},
}


@pytest.mark.parametrize("patch", PENDING_DEFECTS.values(), ids=PENDING_DEFECTS)
@pytest.mark.parametrize("shape", SETTLED_SHAPES)
def test_settled_row_needs_an_unsettled_parked_record(patch, shape):
    bindings, stores, records, did, other = settled_rows(shape)
    records[did + "#intraday-pending"].update(patch)
    assert_one_row_rejected(bindings, stores, did, other)


@pytest.mark.parametrize("patch", PENDING_DEFECTS.values(), ids=PENDING_DEFECTS)
@pytest.mark.parametrize("replacement", [False, True])
def test_current_writer_row_needs_an_unsettled_parked_record(patch, replacement):
    bindings, stores, records, did = current_world(replacement)
    assert run(bindings, stores)["exit_code"] == 0
    records[did + "#intraday-pending"].update(patch)
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


def null_origin_world():
    """The current writer releases a post-resume target to itself with a null origin."""
    producer, stores, source, _, pending = world("2026-12-01T08:00:00Z", replacement=False)
    resume(source)
    for key in ("operator_pause_window", "session_admission"):
        source["metadata"][key]["resumed_at"] = "2026-12-01T09:00:00Z"
    producer.tick([source], NOW)
    records = stores[source["binding_id"]]._decision_records
    return [source], stores, records, pending["decision_id"]


@pytest.mark.parametrize("mixed", [False, True])
def test_self_release_origin_is_null_or_complete(mixed):
    bindings, stores, records, did = null_origin_world()
    marker = records[did + "#intraday-enqueued"]
    assert marker["decision_origin"] is None
    if mixed:
        other = add_sample(stores, records, did, bindings[0]["binding_id"], "-other")
    assert run(bindings, stores)["exit_code"] == 0
    records[did + "#intraday-enqueued"] = {**marker, "decision_origin": {}}
    report = run(bindings, stores)
    assert report["exit_code"] == 1
    assert report["failures"] == ["invalid_outcome_evidence:" + did]
    if mixed:
        assert other in [row["decision_id"] for row in report["decisions"]]


@pytest.mark.parametrize("key,value", [
    ("retired_binding_id", ""), ("retired_binding_id", None), ("release_binding", {}),
    ("release_binding", None), ("retired_at", None), ("target_open_before_retirement", False),
])
def test_self_release_settlement_carries_no_retirement_context(key, value):
    bindings, stores, records, did = current_world(False)
    assert run(bindings, stores)["exit_code"] == 0
    records[did + "#intraday-settlement"] = {**records[did + "#intraday-settlement"], key: value}
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


def current_self_release():
    return current_world(False)


def current_replacement():
    return current_world(True)


def cut_over():
    bindings, stores, records, did, _ = cut_over_world()
    return bindings, stores, records, did


def daily_expired():
    """The real writer closes a paused target as operator_paused."""
    producer, stores, old, destination, pending = world("2026-12-02T00:30:00Z")
    bindings = [old, destination]
    resume(destination)
    producer.tick(bindings, NOW)
    for binding in bindings:
        stores.setdefault(binding["binding_id"], type(stores[old["binding_id"]])())
    return bindings, stores, stores[old["binding_id"]]._decision_records, pending["decision_id"]


def assert_missing_key_fails(build, suffix, path, mixed):
    """Every writer stores these keys, so a dropped key is not the null it may hold."""
    bindings, stores, records, did = build()
    if mixed:
        other = add_sample(stores, records, did, bindings[0]["binding_id"], "-other")
        if build is cut_over:
            records[other + "#intraday-enqueued"].update(
                released_at="2026-12-02T12:00:00Z", decision_origin=writer_origin(
                    records[other + "#intraday-pending"], bindings, bindings[1]))
    before = run(bindings, stores)
    assert before["failures"] == []
    record = records[did + suffix] = deepcopy(records[did + suffix])
    for key in path[:-1]:
        record = record[key]
    del record[path[-1]]
    report = run(bindings, stores)
    assert_failed(report, "invalid_outcome_evidence", did)
    assert report["failures"] == ["invalid_outcome_evidence:" + did]
    if mixed:
        assert other in [row["decision_id"] for row in report["decisions"]]


@pytest.mark.parametrize("build", [current_self_release, current_replacement, cut_over])
@pytest.mark.parametrize("mixed", [False, True])
def test_pending_record_without_its_fill_key_fails(build, mixed):
    assert_missing_key_fails(build, "#intraday-pending", ["fill"], mixed)


@pytest.mark.parametrize("mixed", [False, True])
def test_expired_settlement_without_its_fill_key_fails(mixed):
    assert_missing_key_fails(daily_expired, "#intraday-settlement", ["fill"], mixed)


@pytest.mark.parametrize("key", ["decision_origin", "released_at"])
@pytest.mark.parametrize("build", [current_self_release, current_replacement, null_origin_world])
@pytest.mark.parametrize("mixed", [False, True])
def test_current_marker_without_a_written_key_fails(key, build, mixed):
    assert_missing_key_fails(build, "#intraday-enqueued", [key], mixed)


@pytest.mark.parametrize("key", ["artifact_checksum", "retired_at"])
@pytest.mark.parametrize("replacement", [False, True])
def test_decision_origin_without_a_written_key_fails(key, replacement):
    """Both values may be null, so the decision is left without a checksum to compare."""
    bindings, stores, records, did = current_world(replacement)
    if records[did + "#intraday-enqueued"]["decision_origin"] is None:
        pytest.skip("this release stamps no origin")
    edit_decision(records, did, lambda record: record["decision_out"]["metadata"].pop("artifact_checksum", None))
    records[did + "#intraday-enqueued"]["decision_origin"]["artifact_checksum"] = None
    assert run(bindings, stores)["failures"] == []
    del records[did + "#intraday-enqueued"]["decision_origin"][key]
    report = run(bindings, stores)
    assert_failed(report, "invalid_outcome_evidence", did)
    assert report["failures"] == ["invalid_outcome_evidence:" + did]


# Two-field markers: the writer before 1a245a5ab6 enqueued with the source binding only.
TWO_KEYS = {"decision_id", "enqueued"}
SOURCE_RETIRED_END = "2026-12-02T20:00:00Z"


def two_field_world(*, replacement=False):
    bindings, stores, records, did = released_world(replacement=replacement)
    marker = records[did + "#intraday-enqueued"]
    records[did + "#intraday-enqueued"] = {key: marker[key] for key in TWO_KEYS}
    return bindings, stores, records, did


def test_two_field_marker_is_judged_like_a_self_release_and_waits_for_a_clock():
    bindings, stores, _, did = two_field_world()
    report = run(bindings, stores)
    assert report["failures"] == [] and report["legacy"] == []
    assert report["waiting"] == ["release_time_missing:" + did]
    assert report["exit_code"] == 77


def test_two_field_marker_matches_the_three_field_self_release_verdict():
    for closed in (False, True):
        three = released_world(replacement=False)
        two = two_field_world()
        if closed:
            retire_destination(three[0])
            retire_destination(two[0])
        a, b = run(three[0], three[1]), run(two[0], two[1])
        assert [k.split(":")[0] for k in a["waiting"]] == [k.split(":")[0] for k in b["waiting"]]
        assert (a["exit_code"], bool(a["legacy"]), bool(a["failures"])) == (b["exit_code"], bool(b["legacy"]), bool(b["failures"]))


def test_two_field_marker_on_a_retired_source_is_unproven_not_invalid():
    bindings, stores, _, did = two_field_world()
    retire_destination(bindings)
    report = run(bindings, stores)
    assert report["waiting"] == ["release_pause_unproven:" + did]
    assert report["exit_code"] == 77 and report["failures"] == report["legacy"] == []


@pytest.mark.parametrize("keys", [
    {"decision_id", "enqueued", "released_at"},
    {"decision_id", "enqueued", "decision_origin"},
    {"decision_id", "enqueued", "released_to_binding_id", "released_at"},
    {"decision_id", "enqueued", "released_to_binding_id", "decision_origin"},
    {"decision_id", "released_to_binding_id"},
    {"decision_id"},
    {"decision_id", "enqueued", "other"},
])
def test_only_the_exact_old_key_sets_are_accepted(keys):
    bindings, stores, records, did = two_field_world()
    retire_destination(bindings)
    records[did + "#intraday-enqueued"] = {key: {"decision_id": did, "enqueued": 1}.get(key) for key in keys}
    records[did + "#intraday-enqueued"]["released_to_binding_id"] = (
        bindings[0]["binding_id"] if "released_to_binding_id" in keys else None) or None
    if "released_to_binding_id" not in keys:
        del records[did + "#intraday-enqueued"]["released_to_binding_id"]
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("build", [current_self_release, current_replacement])
def test_five_field_marker_with_an_extra_key_fails(build):
    bindings, stores, records, did = build()
    assert run(bindings, stores)["failures"] == []
    records[did + "#intraday-enqueued"] = {**records[did + "#intraday-enqueued"], "unexpected": 1}
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


def test_five_field_marker_without_released_at_still_fails():
    bindings, stores, records, did = two_field_world()
    records[did + "#intraday-enqueued"].update(released_to_binding_id=bindings[0]["binding_id"], decision_origin=None)
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


def test_two_field_marker_cannot_release_to_a_replacement_named_by_the_settlement():
    bindings, stores, _, did = two_field_world(replacement=True)
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


@pytest.mark.parametrize("settled_at", ["2026-12-02T20:00:01Z", "2026-11-01T00:00:00Z"])
def test_two_field_settled_clock_outside_the_source_lifetime_fails(settled_at):
    bindings, stores, records, did = two_field_world()
    retire_destination(bindings)
    records[did + "#intraday-settlement"]["settled_at"] = settled_at
    assert_failed(run(bindings, stores), "invalid_outcome_evidence", did)


def test_two_field_whole_release_window_paused_fails():
    bindings, stores, _, did = two_field_world()
    source = retire_destination(bindings)
    # The operator pause runs from the decision clock to RESUMED; a market pause takes over to the retirement.
    source["metadata"]["operator_pause_window"]["paused_at"] = "2026-12-01T07:00:00Z"
    market_pause(source, RESUMED, SOURCE_RETIRED_END)
    assert_failed(run(bindings, stores), "paused_enqueued", did)


def test_two_field_settled_clock_inside_a_pause_fails():
    bindings, stores, records, did = two_field_world()
    source = retire_destination(bindings)
    market_pause(source, "2026-12-02T12:30:00Z", "2026-12-02T13:00:00Z")
    records[did + "#intraday-settlement"]["settled_at"] = "2026-12-02T12:30:00Z"
    assert_failed(run(bindings, stores), "settled_while_paused", did)


def test_two_field_partly_paused_window_is_never_a_pass():
    bindings, stores, _, did = two_field_world()
    source = retire_destination(bindings)
    market_pause(source, "2026-12-02T12:00:00Z", "2026-12-02T13:00:00Z")
    report = run(bindings, stores)
    assert report["waiting"] == ["release_pause_unproven:" + did]
    assert report["exit_code"] == 77 and report["failures"] == report["legacy"] == []


HOSTED_DAYS = ["2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24", "2026-11-27", "2026-11-30"]


def retarget(records, did, day):
    """Move one decision to another target day, keeping every record consistent."""
    from datetime import date, timedelta
    target = date.fromisoformat(day)
    decided = (target - timedelta(days=1)).isoformat() + "T08:00:00Z"
    following = (target + timedelta(days=1)).isoformat()
    for name in ("#intraday-pending", "#intraday-settlement"):
        record = records[did + name]
        record["plan"].update(decision_day=decided[:10], target_day=day, decision_time=decided,
                              execution_target_bar_start=day + "T01:00:00Z",
                              expires_at=following + "T00:55:00Z")
        record["decision_out"]["timestamp"] = decided
        if "target_day" in record:
            record["target_day"] = day
    fill = records[did + "#intraday-settlement"]["fill"]
    fill.update(bar_start=day + "T09:00:00+08:00", price_observed_at=following + "T07:34:57+08:00")
    return decided


HOSTED_SETTLEMENT_KEYS = {"binding_id", "decision_id", "decision_out", "direction", "fill", "plan",
                          "settlement_mode", "status", "symbol"}


def test_hosted_shape_replay_has_no_failure_and_exits_77():
    # The base row is the three-field row of 2026-12-02, released to the still open replacement.
    bindings, stores, records, base = released_world(replacement=True)
    source = bindings[0]
    source["effective_at"] = "2026-11-18T07:00:02Z"
    source["retired_at"] = "2026-12-02T10:12:43Z"
    assert set(records[base + "#intraday-enqueued"]) == OLD_KEYS
    records[base + "#intraday-settlement"]["retired_at"] = source["retired_at"]
    two_field = []
    for number, day in enumerate(HOSTED_DAYS):
        did = add_sample(stores, records, base, source["binding_id"], f"-{number}")
        del records[did + "#intraday-enqueued"]["released_to_binding_id"]
        decided = retarget(records, did, day)
        # Each decision sits in its own decision-day slot, as the writer indexes it.
        del records[index_slot_id(source["binding_id"], "2026-12-01", 1)]
        records[index_slot_id(source["binding_id"], decided[:10], 0)] = {"decision_id": did}
        settlement = records[did + "#intraday-settlement"]
        for key in set(settlement) - HOSTED_SETTLEMENT_KEYS:
            del settlement[key]
        if number:  # the hosted rows carry grading_marks on five of the six
            settlement["grading_marks"] = {}
        if day == "2026-11-30":
            settlement["fill"]["price_observed_at"] = "2026-12-01T07:37:54+08:00"
        assert set(records[did + "#intraday-enqueued"]) == TWO_KEYS
        two_field.append(did)
    report = run(bindings, stores)
    assert report["failures"] == []
    assert report["exit_code"] == 77
    # The two-field rows can only be released to the source; the pause history leaves them unproven.
    assert sorted(report["waiting"]) == sorted(["release_time_missing:" + base]
                                               + ["release_pause_unproven:" + did for did in two_field])
    assert report["legacy"] == []
