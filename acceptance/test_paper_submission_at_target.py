"""Isolated snapshots only. No hosted clients, database or trading operations."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import subprocess
import sys

import pytest

from acceptance import paper_submission_at_target as audit

START = "2026-11-19T00:00:00Z"
END = "2026-11-19T02:00:00Z"
NOW = datetime(2026, 11, 19, 3, tzinfo=timezone.utc)


def check(batch, verdict="pending"):
    result = audit.audit(batch, now=NOW)
    assert result["verdict"] == verdict, result
    assert result["exit_code"] == {"passed": 0, "failed": 1, "pending": 77}[verdict]
    return result


@pytest.fixture(scope="module")
def witness(tmp_path_factory):
    # Use the actual no-order publisher and the viewer's GET response. This
    # catches mismatches hidden by hand-writing identical source and BFF keys.
    from services.control_plane.bff.test_tj_e2e_005_trade_journeys_read_api import _direct_client
    from services.execution.lean_runtime.test_paper_submission_no_trade_status import produce_case
    from services.trade_journey.test_lifecycle_projector import _RecordingRelationalStore, RelationalLifecycleProjector

    with pytest.MonkeyPatch.context() as mp:
        _, [event], _, _ = produce_case("already_at_target", tmp_path_factory.mktemp("noop"), mp)
    event["metadata"]["source_worker"] = "paper-signal-producer"
    event["metadata"]["persona_id"] = event["authority_refs"]["persona_id"] = audit.PERSONAS[0]
    row = dict(ingested_seq=100, ingested_at=event["created_at"], created_at=event["created_at"],
               event_id=event["event_id"], event_type=event["event_type"], payload=event)
    store = _RecordingRelationalStore()
    projector = RelationalLifecycleProjector(store, clock=lambda: END)
    assert projector.project_records([row], mode="live", source_high_watermark=100).accepted == 1
    from services.trade_journey.materializer import identity_summary

    # Seed the two earlier stages and the shared dimensions normally added by
    # the relational reader. A standalone submission is only a partial read.
    order = store.mutations[-1].stages[-1].contract_fields
    prior = [{**{key: order[key] for key in ("journey_id", "tenant_id", "environment", "occurred_at",
                                             "source", "persona_id", "signal_id", "binding_id")},
              "stage": stage, "stage_status": "succeeded", "event_id": stage, "sequence": index}
             for index, stage in enumerate(("signal_generation", "trade_decision"), 1)]
    api, reader = _direct_client([*prior, order])
    snapshot = reader.materializer.projections[0].snapshot
    snapshot.update(identity_summary(order, snapshot["identifiers"]))
    with api:
        response = api.get(audit.probe.BASE + "/" + event["journey_id"] + "?tenant_id=tenant-dev&environment=paper",
                           headers={"Authorization": "Bearer local:viewer:tenant-dev"})
    assert response.status_code == 200
    return row, response.json()


@pytest.fixture
def batch(witness):
    row, detail = deepcopy(witness)
    event = row["payload"]
    owners = {pid: {"tenant_id": "tenant-dev", "binding_ids": ["binding-" + pid], "row_count": 0}
              for pid in audit.PERSONAS}
    owners[audit.PERSONAS[0]].update(binding_ids=[event["binding_id"]], row_count=1)
    return {"manifest": {"deployedAt": START, "bffCommit": "a" * 40}, "deploy_run": "123",
            "scope": {"since": START, "through": END, "complete": True, "truncated": False,
                      "baseline_seq": 10, "high_watermark": 100, "event_types": sorted(audit.TYPES),
                      "personas": owners},
            "pages": [{"after_seq": 10, "has_more": False, "rows": [row]}],
            "positions": {}, "journeys": {event["journey_id"]: detail}}


def source(batch):
    return batch["pages"][0]["rows"][0]["payload"]


def journey(batch):
    return next(iter(batch["journeys"].values()))["data"]


def test_publisher_to_viewer_and_stdin(batch):
    result = check(batch, "passed")
    assert result["first"]["reason_detail"] == {
        "target_notional": 10000, "existing_same_direction_exposure": 10125,
        "existing_same_direction_weight": 0.100938, "requested_quantity": 45,
        "also_zero_caps": ["max_single_name_weight"]}
    for raw, code in ((json.dumps(batch), 0), ("{}", 77), ('{"a":1,"a":2}', 77)):
        proc = subprocess.run([sys.executable, "-m", "acceptance.paper_submission_at_target"],
                              input=raw, capture_output=True, text=True, timeout=30)
        assert proc.returncode == code == json.loads(proc.stdout)["exit_code"], proc.stderr


def add_row(batch, seq, kind, *, pid=audit.PERSONAS[0], paired=None):
    page = batch["pages"][-1]
    row = deepcopy(batch["pages"][0]["rows"][0])
    event = row["payload"]
    owner = batch["scope"]["personas"][pid]
    owner["row_count"] += 1
    eid = f"event-{seq}"
    row.update(event_id=eid, event_type=kind, ingested_seq=seq)
    event.update(event_id=eid, event_type=kind, journey_id=f"tj-{seq}", signal_id=f"signal-{seq}",
                 binding_id=owner["binding_ids"][0])
    if paired:
        event[paired] = source(batch)[paired]
    event["authority_refs"]["persona_id"] = pid
    event["aggregate_id"] = event["journey_id"]
    event["correlation_envelope"].update(event_id=eid, journey_id=event["journey_id"])
    event["metadata"].update(persona_id=pid, binding_id=event["binding_id"],
                             signal_id=event["signal_id"], journey_id=event["journey_id"])
    page["rows"].append(row)
    scope = batch["scope"]
    scope["high_watermark"] = max(seq, scope["high_watermark"])
    return row


def reject(batch, seq, price=217.5, **kwargs):
    event = add_row(batch, seq, "order_rejection", **kwargs)["payload"]
    meta = event["metadata"]
    meta.pop("no_trade_sizing_evidence")
    meta.pop("no_trade_at_submission")
    meta.update(market_price=price, reject_reason=audit.LIMIT, broker_submission_status=audit.LIMIT, reason=audit.LIMIT,
                risk_reason=audit.LIMIT, order_status="rejected", risk_status="rejected",
                reason_code="long_cash", binding_limit="max_single_name_weight")
    meta["submission_sizing_evidence"].update(dated_price=price, binding_limit="max_single_name_weight")
    event["metrics"] = dict(action="BUY", rejected_order_count=1, submitted_to_broker=False, fill_quantity=0)
    return add_position(batch, event, price)


def add_position(batch, event, price):
    meta = event["metadata"]
    position = {key: event[key] for key in ("event_id", "journey_id", "signal_id", "tenant_id", "binding_id")}
    position.update(position_quantity_before=45, instrument_id=meta["instrument_id"], side="buy",
                    dated_price=price, persona_id=meta["persona_id"], reserved_underlying=0,
                    other_same_direction_exposure=0)
    batch["positions"][event["event_id"]] = position
    return position


@pytest.mark.parametrize("kind", sorted(audit.TYPES))
def test_earlier_buy_cannot_be_hidden_by_later_no_trade(batch, kind):
    event = add_row(batch, 99, kind)["payload"]
    meta = event["metadata"]
    del meta["no_trade_at_submission"], meta["no_trade_sizing_evidence"]
    meta.update(broker_submission_status="filled", order_status="filled", decision_status="submitted",
                reason_code="long_cash", reason="long_cash", binding_limit="requested_units")
    meta["submission_sizing_evidence"].update(permitted_units=45, binding_limit="requested_units")
    if kind == "order_rejection":
        meta.update(reject_reason="max_single_name_weight", broker_submission_status="max_single_name_weight",
                    order_status="rejected", risk_status="rejected")
        event["metrics"] = dict(action="BUY", rejected_order_count=1, fill_quantity=0)
    elif kind in ("order_submitted", "order_accepted"):
        event["metrics"] = dict(action="paper_" + kind, order_quantity=45, order_price=225)
    else:
        event["metrics"] = dict(action="BUY", fill_quantity=45, submitted_to_broker=True)
        event["quantity"] = 45
    pos = add_position(batch, event, 225)
    pos["position_quantity_before"] = 100
    result = check(batch, "failed")
    assert result["first"]["event_id"] == "event-99"
    assert result["first"]["existing_same_direction_exposure"] == 22500
    assert "orders" not in result["first"] and not result["rejections"]
    assert any(reason.endswith(":event-99") for reason in result["failed"])

    pos["position_quantity_before"] = 44
    assert check(batch, "passed")["first"]["event_id"] == source(batch)["event_id"]
    batch["positions"].clear()
    assert "orders" not in check(batch)["first"]


def test_buy_to_close_exhausted_short_is_not_a_same_direction_submission(batch):
    event = add_row(batch, 99, "paper_order_simulated")["payload"]
    meta = event["metadata"]
    del meta["submission_sizing_evidence"], meta["no_trade_sizing_evidence"]
    meta.update(kind="stock_future", close_leg=True, holding_quantity=-2, reserved_close_quantity=2,
                broker_submission_status="position_already_closed", reason="position_already_closed",
                reason_code="position_already_closed", binding_limit="position_already_closed")
    assert check(batch, "passed")["first"]["event_id"] == source(batch)["event_id"]
    meta["reserved_close_quantity"] = 0
    check(batch)
    meta.update(holding_quantity=0, close_leg=False)
    check(batch)


def test_paired_simulated_fill_fails_even_without_a_separate_book(batch):
    event = add_row(batch, 111, "paper_order_simulated", paired="signal_id")["payload"]
    event["metrics"]["fill_quantity"] = 45
    assert "paired_paper_order_simulated:event-111" in check(batch, "failed")["failed"]
    del event["metrics"]
    check(batch)


def test_publisher_fill_chain_uses_pre_trade_target_and_each_events_position(batch, tmp_path, monkeypatch):
    from services.execution.lean_runtime.test_paper_submission_no_trade_status import produce_case

    _, emitted, _, _ = produce_case("fill", tmp_path, monkeypatch)
    chain = [e for e in emitted if e["event_type"] in audit.TYPES]
    assert [e["event_type"] for e in chain] == ["order_submitted", "order_accepted", "paper_fill_simulated"]
    for seq, event in enumerate(chain, 91):
        # Re-key the fixed publisher IDs to avoid colliding with the witness.
        row = add_row(batch, seq, event["event_type"])
        row["payload"] = event
        event["event_id"] = event["correlation_envelope"]["event_id"] = row["event_id"]
        meta = event["metadata"]
        meta["persona_id"] = event["authority_refs"]["persona_id"] = audit.PERSONAS[0]
        pos = add_position(batch, event, meta["submission_sizing_evidence"]["dated_price"])
        pos["position_quantity_before"] = meta["position_quantity_before"]
    check(batch, "passed")
    del batch["positions"]["event-92"]
    check(batch)
    target = chain[0]["metadata"]["pre_trade_sizing"]["target_notional"]
    batch["positions"]["event-91"]["other_same_direction_exposure"] = target
    assert check(batch, "failed")["first"]["event_type"] == "order_submitted"


def test_fifth_rejection_on_second_page_even_when_another_read_is_missing(batch):
    for seq in range(101, 105):
        reject(batch, seq)
    batch["pages"][0]["has_more"] = True
    batch["pages"].append({"after_seq": 104, "has_more": False, "rows": []})
    position = reject(batch, 105, 225)
    result = check(batch, "failed")
    assert result["failed"] == ["at_target_single_name_rejection:event-105"]
    assert len(result["rejections"]) == 5
    assert result["rejections"][0]["existing_same_direction_exposure"] == 9787.5
    assert result["rejections"][-1]["existing_same_direction_exposure"] == 10125
    position["position_quantity_before"] = 44
    check(batch, "passed")
    position["other_same_direction_exposure"] = 100
    batch["journeys"].clear()
    batch["positions"].pop("event-101")
    assert check(batch, "failed")["pending"]


@pytest.mark.parametrize("pid", audit.PERSONAS)
def test_rollovers_reservations_and_signed_holdings(batch, pid):
    batch["scope"]["personas"][pid]["binding_ids"].insert(0, "retired")
    pos = reject(batch, 115, 225, pid=pid)
    pos["position_quantity_before"] = -45
    assert check(batch, "passed")["rejections"][0]["existing_same_direction_exposure"] == 0
    pos["reserved_underlying"] = 10000
    check(batch)
    event = batch["pages"][0]["rows"][-1]["payload"]
    event["metadata"]["submission_sizing_evidence"]["reservations_applied"] = 1
    check(batch, "failed")
    event["metadata"]["side"] = pos["side"] = "sell"
    event["metrics"]["action"] = "SELL"
    assert not check(batch, "passed")["rejections"][0]["reached_buy"]


@pytest.mark.parametrize("key", ["position_quantity_before", "dated_price", "instrument_id", "binding_id",
                                 "journey_id", "event_id", "signal_id", "persona_id", "side",
                                 "reserved_underlying", "other_same_direction_exposure"])
def test_rejection_requires_attributed_book(batch, key):
    position = reject(batch, 111)
    position.pop(key)
    check(batch)


def test_no_natural_sample_or_empty_range_is_pending(batch):
    batch["pages"][0]["rows"].clear()
    batch["scope"]["high_watermark"] = 10
    batch["scope"]["personas"][audit.PERSONAS[0]]["row_count"] = 0
    assert check(batch)["pending"] == ["no_natural_reached_buy"]


@pytest.mark.parametrize("case", ["rounding", "sell", "strategy_hold"])
def test_reason_alone_cannot_witness_reached_buy(batch, case):
    event = source(batch)
    meta = event["metadata"]
    if case == "rounding":
        meta["submission_sizing_evidence"]["dated_price"] = 217.5
        meta["market_price"] = 217.5
        meta["no_trade_sizing_evidence"].update(existing_same_direction_exposure=9787.5,
                                                existing_same_direction_weight=round(9787.5 / 100309.124688, 6))
    elif case == "sell":
        meta["side"], event["metrics"]["action"] = "sell", "SELL"
    else:
        meta.pop("no_trade_at_submission")
        meta.pop("no_trade_sizing_evidence")
        meta.update(broker_submission_status="not_submitted_signal_noop", noop_reason="already_at_target")
        event["metrics"]["action"] = "HOLD"
    assert check(batch)["first"] is None


def test_first_by_instant_then_ingestion_never_skips_a_missing_journey(batch):
    row = add_row(batch, 110, "paper_order_simulated", pid=audit.PERSONAS[1])
    assert check(batch, "passed")["first"]["event_id"] == source(batch)["event_id"]
    row["created_at"] = row["payload"]["created_at"] = "2026-11-19T08:59:00+08:00"
    row["payload"]["correlation_envelope"]["event_time"] = row["created_at"]
    assert check(batch)["first"]["event_id"] == "event-110"
    row["payload"]["metadata"].pop("no_trade_sizing_evidence")
    check(batch)


def test_exact_redelivery_deduplicates_but_conflicting_identity_does_not(batch):
    rows = batch["pages"][0]["rows"]
    rows.append(deepcopy(rows[0]))
    assert check(batch, "passed")["rows"] == 1
    rows[-1]["payload"]["metadata"]["side"] = "sell"
    check(batch)


@pytest.mark.parametrize("kind", ["order_submitted", "order_accepted", "order_rejection", "paper_fill_simulated"])
@pytest.mark.parametrize("link", ["signal_id", "journey_id"])
def test_any_paired_order_rejection_or_fill_is_a_failure(batch, kind, link):
    add_row(batch, 111, kind, paired=link)
    assert "paired_" + kind + ":event-111" in check(batch, "failed")["failed"]


@pytest.mark.parametrize("case", ["since", "through", "future", "naive", "cutoff", "missing_persona",
                                  "count", "types", "cursor", "watermark", "more", "truncated", "incomplete"])
def test_incomplete_scope_never_passes(batch, case):
    scope, page = batch["scope"], batch["pages"][0]
    if case == "since":
        scope["since"] = "2026-11-19T00:00:01Z"
    elif case == "through":
        scope["through"] = START
    elif case == "future":
        scope["through"] = "2026-11-19T03:00:01Z"
    elif case == "naive":
        scope["through"] = END[:-1]
    elif case == "cutoff":
        page["rows"][0]["created_at"] = source(batch)["created_at"] = START
    elif case == "missing_persona":
        scope["personas"].pop(audit.PERSONAS[-1])
    elif case == "count":
        scope["personas"][audit.PERSONAS[1]]["row_count"] = 1
    elif case == "types":
        scope["event_types"].remove("order_rejection")
    elif case == "cursor":
        page["after_seq"] += 1
    elif case == "watermark":
        scope["high_watermark"] += 1
    elif case == "more":
        page["has_more"] = True
    elif case == "truncated":
        page["truncated"] = True
    else:
        scope["complete"] = False
    check(batch)


@pytest.mark.parametrize(("path", "value"), [
    ("metadata.source_worker", "controlled-stimulus"), ("source_mode", "replay"), ("tenant_id", "other"), ("deployment_stage", "live"),
    ("authority_refs.persona_id", audit.PERSONAS[1]), ("binding_id", "other"),
    ("correlation_envelope.producer", "probe"), ("event_id", "other"), ("metadata.fixture_source", "test"),
    ("metadata.signal_id", "other"), ("metadata.journey_id", "other"), ("metrics.action", "HOLD"),
    ("metadata.target_notional", -1), ("metadata.target_notional", True), ("metadata.market_price", 50),
    ("metadata.submission_sizing_evidence.dated_price", float("nan")),
    ("metadata.no_trade_sizing_evidence.target_notional", 9999),
    ("metadata.no_trade_sizing_evidence.existing_same_direction_weight", .10125),
    ("metadata.no_trade_sizing_evidence.also_zero_caps", ["bad_cap"]),
    ("metadata.no_trade_sizing_evidence.also_zero_caps", ["gross_limit", "gross_limit"]),
    ("metadata.submitted_to_broker", True), ("metrics.rejected_order_count", 1),
    ("metrics.fill_quantity", 1), ("metadata.broker_order_id", "order"), ("quantity", 1),
    ("metadata.decision_status", "submitted"), ("metadata.permitted_units", 1),
    ("metadata.broker_submission_status", "not_submitted_signal_noop"), ("metadata.reason_code", "flat_view"),
    ("detail.stages.risk_evaluation.status", "rejected"), ("detail.persona_is_probe", True), ("detail.journey_id", "other"), ("detail.status", "completed"),
    ("detail.tenant_id", "other"), ("detail.identifiers.binding_id", ["other"]),
    ("detail.stage_events.order_submission.source_event_id", "other"),
    ("detail.stage_events.order_submission.accepted_live", False),
    ("detail.stage_events.order_submission.stage_status", "succeeded"),
    ("detail.stage_events.order_submission.reason_detail.requested_quantity", 1),
    ("detail.stage_events.fill_management", {"stage_status": "succeeded"}),
    ("detail.outcome.reason_detail.also_zero_caps", []), ("detail.outcome.kind", "normal"),
    ("detail.outcome.reason_detail.existing_same_direction_exposure", 10126),
])
def test_inconsistent_evidence_is_unproven(batch, path, value):
    obj = source(batch) if not path.startswith("detail.") else {"detail": journey(batch)}
    *keys, field = path.split(".")
    for key in keys:
        obj = obj[key]
    obj[field] = value
    check(batch)


@pytest.mark.parametrize("caps", [[], list(audit.CAPS)])
def test_exact_target_and_all_zero_cap_ties(batch, caps):
    meta = source(batch)["metadata"]
    del meta["target_notional"]
    meta["pre_trade_sizing"]["target_notional"] = 10125
    for detail in (meta["no_trade_sizing_evidence"], journey(batch)["outcome"]["reason_detail"],
                   journey(batch)["stage_events"]["order_submission"]["reason_detail"]):
        detail.update(target_notional=10125, also_zero_caps=caps)
    first = check(batch, "passed")["first"]
    assert first["orders"] == first["rejections"] == first["fills"] == 0


def test_missing_or_inconsistent_first_does_not_fall_through_to_later_good_one(batch):
    earlier = add_row(batch, 99, "paper_order_simulated")
    earlier["payload"]["metadata"]["no_trade_sizing_evidence"]["existing_same_direction_weight"] = 0
    result = check(batch)
    assert result["first"]["event_id"] == "event-99"
    assert "orders" not in result["first"]


def test_reading_all_pages_cannot_hide_a_rejection_without_the_no_trade_sample(batch):
    reject(batch, 110, 225)
    batch["pages"][0]["rows"].pop(0)
    batch["scope"]["personas"][audit.PERSONAS[0]]["row_count"] = 1
    assert check(batch, "failed")["first"]["event_id"] == "event-110"
    proc = subprocess.run([sys.executable, "-m", "acceptance.paper_submission_at_target"],
                          input=json.dumps(batch), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 1 and json.loads(proc.stdout)["failed"] == [
        "at_target_single_name_rejection:event-110"]


def test_mid_page_removal_and_noncontiguous_pages(batch):
    reject(batch, 101)
    reject(batch, 104)
    batch["pages"][0]["has_more"] = True
    batch["pages"].append({"after_seq": 104, "has_more": False, "rows": []})
    reject(batch, 110)
    check(batch, "passed")
    batch["pages"][1]["after_seq"] = 105
    assert "incomplete_page" in check(batch)["pending"]
    batch["pages"][1]["after_seq"] = 104
    batch["pages"][0]["rows"].pop(1)
    assert "incomplete_snapshot" in check(batch)["pending"]
