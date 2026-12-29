"""Decision-level diagnostics through the read-only retirement report."""
import json

import pytest

from services.execution.lean_runtime import paper_signal_producer as psp
from services.execution.lean_runtime.test_retirement_release_history import (
    DID, LATER, RELEASE, SINCE, _case, _original_settlement,
)


@pytest.mark.parametrize("target,changes,reason", [
    ("marker", {"decision_origin": {"binding_id": "other"}}, "inconsistent_release_records"),
    ("marker", {"released_to_binding_id": None}, "missing_destination"),
    ("source", {"replacement_binding_id": "rb-old"}, "invalid_forward_cutover"),
    ("destination", {"tenant_id": "other"}, "cross_chain"),
    ("destination", {"metadata": {"tenant_id": "other", "replacement_kind": "forward",
                                  "replacement_parent_binding_id": "rb-old"}}, "inconsistent_binding_scope"),
    ("destination", {"deployment_mode": "live"}, "invalid_paper_binding"),
    ("destination", {"effective_at": LATER}, "invalid_effective_time"),
    ("destination", {"status": "retired", "retired_at": RELEASE}, "destination_already_retired"),
    ("destination", {"status": "failed"}, "invalid_destination_interval"),
    ("snapshot", {"binding_id": "other"}, "snapshot_mismatch"),
    ("marker", {"released_at": "2026-12-15T00:00:00Z"}, "future_release"),
    ("marker", {"released_at": "private-value"}, "invalid_format"),
    ("marker", {"decision_origin": "private-value"}, "invalid_format"),
    ("settlement", {"release_binding": 42}, "invalid_format"),
])
def test_report_preserves_failure_and_adds_only_the_lineage_reason(target, changes, reason):
    report, (destination, source), records, _, worker = _case()
    settled = records[DID + psp.SETTLEMENT_RECORD_SUFFIX]
    targets = {
        "source": source, "destination": destination, "settlement": settled,
        "snapshot": settled["release_binding"], "marker": records[DID + psp.ENQUEUED_RECORD_SUFFIX],
    }
    targets[target].update(changes)
    result = report()
    assert result["exit_code"] == 1 and result["status"] == "failed"
    assert result["failures"] == ["release_lineage:" + DID]
    assert result["waiting"] == []
    assert result["decisions"] == [{
        "decision_id": DID, "retired_binding_id": "rb-old", "target_open_before_retirement": True,
        "outcome": "settled", "reason": None, "release_lineage_reason": reason,
    }]
    assert "private-value" not in json.dumps(result)
    worker.assert_not_called()


@pytest.mark.parametrize("tail_status", ["active", "paused"])
@pytest.mark.parametrize("tenant,reason", [
    ("other", "cross_chain"),
    ("tenant-dev", "invalid_forward_cutover"),
])
def test_report_classifies_existing_destination_outside_forward_chain(tail_status, tenant, reason):
    report, bindings, records, _, worker = _case()
    tail = bindings[0]
    tail["status"] = tail_status
    bindings.append(dict(tail, binding_id="rb-elsewhere", tenant_id=tenant, metadata={}))
    records[DID + psp.ENQUEUED_RECORD_SUFFIX]["released_to_binding_id"] = "rb-elsewhere"
    records[DID + psp.SETTLEMENT_RECORD_SUFFIX]["replacement_binding_id"] = "rb-elsewhere"

    result = report()
    assert result["exit_code"] == 1 and result["status"] == "failed"
    assert result["failures"] == ["release_lineage:" + DID]
    assert result["waiting"] == []
    assert [(row["decision_id"], row["release_lineage_reason"]) for row in result["decisions"]] == [(DID, reason)]
    worker.assert_not_called()


@pytest.mark.parametrize("missing,reason", [
    ("decision_id", "missing_required_field"),
    ("replacement_binding_id", "missing_required_field"),
    ("target_open_before_retirement", "missing_required_field"),
    ("retired_at", "missing_required_field"),
    ("effective_at", "missing_required_field"),
    ("destination", "missing_destination"),
])
def test_report_distinguishes_missing_field_from_absent_binding(missing, reason):
    report, bindings, records, _, worker = _case()
    if missing == "destination":
        bindings.pop(0)
    elif missing == "decision_id":
        del records[DID + psp.ENQUEUED_RECORD_SUFFIX][missing]
    elif missing == "effective_at":
        del bindings[0][missing]
    else:
        del records[DID + psp.SETTLEMENT_RECORD_SUFFIX][missing]
    result = report()
    assert result["exit_code"] == 1
    assert result["failures"] == ["release_lineage:" + DID]
    assert result["waiting"] == []
    assert result["decisions"][0]["release_lineage_reason"] == reason
    worker.assert_not_called()


@pytest.mark.parametrize("target,changes", [
    ("marker", {"decision_id": "other"}),
    ("marker", {"released_to_binding_id": None}),
    ("marker", {"enqueued": True}),
    ("marker", {"decision_origin": {"binding_id": "rb-old", "replacement_binding_id": "rb-new"}}),
    ("marker", {"released_at": RELEASE}),
    ("settled", {"retired_binding_id": "rb-old"}),
    ("settled", {"retired_at": SINCE}),
    ("settled", {"replacement_binding_id": "rb-new"}),
    ("settled", {"target_open_before_retirement": True}),
    ("settled", {"release_binding": {"binding_id": "rb-new"}}),
    ("settled", {"settled_at": SINCE}),
    ("settled", {"decision_id": "other"}),
    ("frozen", {"binding_id": "rb-new"}),
    ("frozen", {"signal_id": "other"}),
    ("pending", {"binding_id": "rb-new"}),
    ("journey", {"parked_at": None}),
    ("journey", {"parked_at": SINCE}),
    ("journey", {"metadata": {"decision_id": "other"}}),
    ("binding", {"binding_id": "rb-new"}),
    ("binding", {"artifact_version": "other"}),
    ("fill", {"price_observed_at": None}),
    ("fill", {"price_observed_at": SINCE}),
    ("fill", {"bar_start": LATER}),
])
def test_legacy_shape_requires_agreeing_park_and_settlement_without_release_evidence(target, changes):
    report, _, records, _, worker = _case()
    _original_settlement(records, DID, "BUY")
    settled = records[DID + psp.SETTLEMENT_RECORD_SUFFIX]
    journey = records[DID + psp.DECISION_JOURNEY_SUFFIX]
    parts = {"marker": records[DID + psp.ENQUEUED_RECORD_SUFFIX], "settled": settled,
             "journey": journey, "binding": journey["binding"], "fill": settled["fill"],
             "pending": records[DID + psp.PENDING_RECORD_SUFFIX], "frozen": settled["decision_out"]}
    parts[target].update(changes)
    result = report()
    assert result["exit_code"] == 1
    assert result["failures"] == ["release_lineage:" + DID]
    assert result["decisions"][0]["release_lineage_reason"] == "missing_destination"
    worker.assert_not_called()


@pytest.mark.parametrize("change", [
    {"created_at": SINCE}, {"created_at": "2026-12-02T07:59:59Z"}, {"created_at": None},
    {"binding_id": "rb-new"}, {"runtime_id": "other"}, {"decision_id": "other"},
    {"tenant_id": "other"}, {"journey_id": "other"}, {"metadata": {"decision_id": "other"}},
])
def test_retained_execution_cannot_contradict_legacy_settlement(change):
    report, _, records, event, worker = _case()
    _original_settlement(records, DID, "BUY")
    event.update(binding_id="rb-old", created_at="2026-12-02T08:01:00Z")
    event.update(change)
    result = report()
    assert result["exit_code"] == 1
    assert result["failures"] == ["original_outcome_conflict:" + DID]
    worker.assert_not_called()


@pytest.mark.parametrize("change", [
    {"released_at": SINCE}, {"released_at": "invalid"},
    {"decision_origin": {"binding_id": "rb-old", "replacement_binding_id": "rb-new"}},
])
def test_explicit_same_destination_cannot_hide_contradictory_release(change):
    report, _, records, _, worker = _case()
    _original_settlement(records, DID, "BUY")
    marker = records[DID + psp.ENQUEUED_RECORD_SUFFIX]
    marker.update(released_to_binding_id="rb-old", released_at="2026-12-02T08:01:00Z", decision_origin=None)
    assert report()["decisions"] == []
    marker.update(change)
    assert report()["failures"] == ["release_lineage:" + DID]
    worker.assert_not_called()


def test_unmarked_price_alone_does_not_establish_a_pre_retirement_execution():
    report, _, records, _, worker = _case()
    _original_settlement(records, DID, "BUY")
    del records[DID + psp.ENQUEUED_RECORD_SUFFIX]
    assert report()["waiting"] == ["release_pending:" + DID]
    worker.assert_not_called()
