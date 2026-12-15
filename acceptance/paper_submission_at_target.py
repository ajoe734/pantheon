"""Audit a trusted paper collector snapshot on stdin. No network or storage access.

Run python3 -m acceptance.paper_submission_at_target. The parent evidence line
owns deployment verification, snapshot completeness and authenticated reads.
See the -DEV evidence manifest for the input contract and exit codes.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import re
import sys

from acceptance.paper_risk_journey_day import probe
from services.trade_journey.hosted_lifecycle_probe import EXPECTED_PRODUCERS, MAX_SIGNAL_PAYLOAD_BYTES, NATURAL_PRODUCER
from services.trade_journey.lifecycle_noop_order import is_noop_order

PERSONAS = probe.binding.DEFAULT_PERSONAS
TYPES = {"order_rejection", "paper_order_simulated", "order_submitted", "order_accepted", "paper_fill_simulated"}
CAPS = ("max_single_name_weight", "max_sector_exposure", "gross_limit", "net_limit",
        "max_leverage", "available_cash_after_fees", "initial_margin")
ORDER_IDS = ("order_id", "client_order_id", "broker_order_id", "broker_trade_id", "fill_id",
             "ledger_entry_id", "reconciliation_id")
DOWNSTREAM = ("broker_acknowledgement", "fill_management", "ledger_booking", "reconciliation")
TARGET = "already_at_target"
LIMIT = "single_name_limit"
MAX_ROWS = 20_000
INVALID = (KeyError, TypeError, AttributeError, ValueError, OverflowError)


class EvidenceGap(ValueError):
    """Fixed diagnostic code, safe for the report."""


def require(ok, reason):
    if not ok:
        raise EvidenceGap(reason)


def identifier(value):
    require(isinstance(value, str) and value and value.strip() == value, "invalid_identifier")
    return value


def number(value, *, positive=False):
    require(probe.number(value) and (not positive or value > 0), "invalid_sizing_number")
    return value


def count(value):
    require(type(value) is int and value >= 0, "invalid_count")
    return value


def validate_source(row, bindings, start, end):
    eid = row["event_id"]
    event = row["payload"]
    require(event["event_id"] == eid and event["event_type"] == row["event_type"] in TYPES,
            "source_mismatch")
    when = probe.timestamp(event["created_at"])
    require(probe.timestamp(row["created_at"]) == when and start < when <= end
            and start < probe.timestamp(row["ingested_at"]) <= end, "outside_window")
    meta = event["metadata"]
    pid = event["authority_refs"]["persona_id"]
    require(bindings.get(identifier(event["binding_id"])) == pid and pid in PERSONAS,
            "owner_mismatch")
    require(event["tenant_id"] == "tenant-dev" and event["deployment_stage"] == "paper"
            and event["execution_mode"] == "paper" and event.get("persona_id", pid) == pid
            and event["environment"] == "paper" and event["source_mode"] == "live"
            and not meta.get("fixture_source") and not event.get("fixture_source")
            and not any(part.get(flag) for part in (event, meta)
                        for flag in ("is_probe", "persona_is_probe", "is_replay"))
            and meta["is_real_order"] is meta["is_real_capital"] is False, "non_natural_source")
    envelope = event["correlation_envelope"]
    require(envelope["producer"] == EXPECTED_PRODUCERS[event["event_type"]]
            and event["aggregate_id"] == event["journey_id"]
            and envelope["tenant_id"] == event["tenant_id"] and envelope["environment"] == "paper"
            and probe.timestamp(envelope["event_time"]) == when
            and envelope["event_id"] == eid and envelope["journey_id"] == event["journey_id"],
            "producer_mismatch")
    for key in ("journey_id", "signal_id", "tenant_id", "binding_id", "environment", "source_mode"):
        require(meta.get(key, event[key]) == identifier(event[key]), "metadata_mismatch")
    require(meta.get("persona_id", pid) == pid, "persona_mismatch")


def snapshot(batch, pending, now):
    """Check a fixed window. Sequence gaps are legal in a filtered event stream."""
    manifest, scope = batch["manifest"], batch["scope"]
    start = probe.timestamp(manifest["deployedAt"])
    end = probe.timestamp(scope["through"])
    require(re.fullmatch("[0-9a-f]{40}", manifest["bffCommit"]) and identifier(batch["deploy_run"])
            and probe.timestamp(scope["since"]) == start < end <= now, "invalid_cutover")
    owners = scope["personas"]
    if (scope.get("complete") is not True or scope.get("truncated") is not False
            or set(scope.get("event_types", [])) != TYPES or set(owners) != set(PERSONAS)):
        pending.append("incomplete_scope")
    bindings = {}
    totals = {}
    for pid in PERSONAS:
        owner = owners.get(pid, {})
        ids = owner.get("binding_ids")
        if (not isinstance(ids, list) or not ids or owner.get("tenant_id") != "tenant-dev"
                or type(owner.get("row_count")) is not int):
            pending.append("missing_persona_scope:" + pid)
            continue
        totals[pid] = count(owner["row_count"])
        for bid in ids:
            require(identifier(bid) not in bindings, "ambiguous_binding")
            bindings[bid] = pid

    pages = batch["pages"]
    require(isinstance(pages, list) and 0 < len(pages) <= MAX_ROWS, "missing_pages")
    cursor = count(scope["baseline_seq"])
    rows, offsets = {}, {}
    received = 0
    for index, page in enumerate(pages):
        if (count(page["after_seq"]) != cursor or page.get("has_more") is not (index < len(pages) - 1)
                or page.get("truncated", False) is not False):
            pending.append("incomplete_page")
        records = page["rows"]
        require(isinstance(records, list), "invalid_page")
        received += len(records)
        require(received <= MAX_ROWS, "row_limit")
        previous = cursor
        for row in records:  # snapshot_after returns newest first within each page
            try:
                eid = identifier(row["event_id"])
                seq = count(row["ingested_seq"])
                if eid in rows:
                    require(rows[eid] == row, "conflicting_replay")
                    continue
                require(seq > previous and seq not in offsets, "invalid_sequence")
                validate_source(row, bindings, start, end)
                rows[eid] = row
                offsets[seq] = eid
                cursor = max(cursor, seq)
            except EvidenceGap as exc:
                pending.append(str(exc))
            except INVALID:
                pending.append("invalid_source_row")
        if cursor == previous and len(pages) > 1:
            pending.append("empty_page")
    counts = Counter(row["payload"]["authority_refs"]["persona_id"] for row in rows.values())
    if cursor != count(scope["high_watermark"]) or any(counts[p] != n for p, n in totals.items()):
        pending.append("incomplete_snapshot")
    return sorted(rows.values(), key=lambda r: (probe.timestamp(r["created_at"]), r["ingested_seq"]))


def position_exposure(event, position, price, side):
    """Compact rejection sizing omits signed holdings. Never invert rounded concentration."""
    meta = event["metadata"]
    for key in ("event_id", "journey_id", "signal_id", "binding_id", "tenant_id"):
        require(position[key] == event[key], "position_owner")
    require(position["persona_id"] == event["authority_refs"]["persona_id"]
            and position["instrument_id"] == identifier(meta["instrument_id"])
            and number(position["dated_price"]) == price and position["side"] == side,
            "position_scope")
    quantity = number(position["position_quantity_before"])
    multiplier = number(meta.get("multiplier", 1), positive=True)
    if meta["kind"] == "cash_share":
        require(multiplier == 1, "invalid_multiplier")
    else:
        require(meta["kind"] == "stock_future" and "multiplier" in meta, "missing_multiplier")
    other = number(position["other_same_direction_exposure"])
    reserved = number(position["reserved_underlying"])
    reservations = count(meta["submission_sizing_evidence"].get("reservations_applied", 0))
    require(other >= 0 and reserved >= 0 and (not reserved or reservations), "invalid_reservations")
    units = max(0, quantity if side == "buy" else -quantity)
    return number(units * multiplier * price + other + reserved)


def has_order_or_rejection(event):
    """A simulated order can be a no-op, unlike the other scoped event types."""
    if event["event_type"] != "paper_order_simulated":
        return True
    metrics = event.get("metrics")
    parts = (event, event["metadata"], metrics if isinstance(metrics, dict) else {})
    return not is_noop_order(event) or any(
        part.get(key) in ("filled", "submitted", "accepted", "rejected") for part in parts
        for key in ("broker_submission_status", "order_status")
    ) or any(part.get(key) for part in parts for key in ORDER_IDS + ("order_quantity", "order_count", "fill_count"))


def submission(event, positions, single_name):
    meta = event["metadata"]
    kind = event["event_type"]
    status = meta.get("broker_submission_status")
    execution = has_order_or_rejection(event)
    if (not execution and not meta.get("no_trade_at_submission") and "no_trade_sizing_evidence" not in meta
            and (meta.get("duplicate_retry") is True or
                 status in ("not_submitted_signal_noop", "not_submitted_signal_filtered"))):
        return None
    side = meta["side"].lower()
    # The lifecycle children of a fill use the stage name as their action.
    action = event["metrics"]["action"].lower()
    require(side in ("buy", "sell") and (action == side or (
        kind in ("order_submitted", "order_accepted") and action == "paper_" + kind
    )) and all(part.get(key, side).lower() == side for part in (event, meta) for key in ("action", "side")),
            "invalid_side")
    if side == "sell" and not single_name:
        return None
    # The futures buy-to-close path exits before sizing when there is no
    # unreserved short left. A reason string alone cannot prove this.
    if (not execution and status == "position_already_closed" and meta["kind"] == "stock_future"
            and meta.get("close_leg") is True and meta.get("no_trade_at_submission") is True
            and meta["order_status"] == "not_submitted" and meta["decision_status"] == "no_order"
            and count(meta["permitted_units"]) == 0 and "submission_sizing_evidence" not in meta
            and "no_trade_sizing_evidence" not in meta
            and number(meta["reserved_close_quantity"]) >= max(0, -number(meta["holding_quantity"]))):
        return None
    sizing = meta["submission_sizing_evidence"]
    price = number(sizing["dated_price"], positive=True)
    if meta["kind"] == "cash_share" and meta.get("order_type", "MARKET").upper() == "MARKET":
        require(number(meta["market_price"]) == price, "inconsistent_market_price")
    # Same precedence as _compute_submission_sizing_evidence. A stale decision
    # price or requested quantity cannot substitute for the submission book.
    target = next((part["target_notional"] for part in (
        meta, meta.get("pre_trade_sizing") or {}, meta.get("expression_decision") or {}
    ) if part.get("target_notional") is not None), None)
    target = number(target, positive=True)
    if execution or "no_trade_sizing_evidence" not in meta:
        exposure = position_exposure(event, positions[event["event_id"]], price, side)
    else:
        diag = meta["no_trade_sizing_evidence"]
        exposure = number(diag["existing_same_direction_exposure"])
        require(exposure >= 0 and number(diag["target_notional"]) == target, "inconsistent_target")
        if event["event_id"] in positions:
            actual = position_exposure(event, positions[event["event_id"]], price, side)
            require(round(actual, 6) == exposure, "inconsistent_exposure")
    return {"event_id": event["event_id"], "event_type": kind, "journey_id": event["journey_id"],
            "persona_id": event["authority_refs"]["persona_id"], "binding_id": event["binding_id"],
            "signal_id": event["signal_id"], "created_at": event["created_at"], "side": side,
            "dated_price": price, "target_notional": target, "existing_same_direction_exposure": exposure,
            "reached_buy": side == "buy" and exposure >= target}


def no_order_fields(part):
    return (not any(part.get(key) for key in ORDER_IDS)
            and part.get("submitted_to_broker", False) is False
            and all(number(part.get(key, 0)) == 0 for key in (
                "fill_quantity", "filled_quantity", "order_quantity", "order_count", "rejected_order_count",
                "fill_count", "permitted_units")))


def verify_no_trade(event, sample):
    meta, metrics = event["metadata"], event["metrics"]
    sizing, diag = meta["submission_sizing_evidence"], meta["no_trade_sizing_evidence"]
    require(meta["source_worker"] == NATURAL_PRODUCER, "not_natural_signal")
    require(is_noop_order(event, meta) and number(event["quantity"]) == 0
            and event.get("broker_submission_status", "no_trade_at_submission") == "no_trade_at_submission"
            and all(no_order_fields(part) for part in (event, metrics, meta))
            and metrics["submitted_to_broker"] is meta["submitted_to_broker"] is False
            and number(metrics["fill_quantity"]) == 0 and count(metrics["noop_count"]) == 1
            and meta["broker_submission_status"] == "no_trade_at_submission"
            and meta["no_trade_at_submission"] is True and meta["order_status"] == "not_submitted"
            and meta["decision_status"] == "no_order" and meta["risk_status"] == "skipped"
            and meta["reservation_released"] is True and not meta.get("reject_reason")
            and not meta.get("sim_fill_flag") and not meta.get("duplicate_retry"), "invalid_no_trade")
    require(meta["reason_code"] == meta["binding_limit"] == sizing["binding_limit"] == TARGET
            and all(part.get(key, TARGET) == TARGET for part in (event, meta)
                    for key in ("reason", "reason_code", "noop_reason", "filter_reason"))
            and count(meta["permitted_units"]) == count(sizing["permitted_units"]) == 0,
            "invalid_reason")
    weight = number(diag["existing_same_direction_weight"], positive=True)
    capital = number(sizing["capital"], positive=True)
    require(round(sample["existing_same_direction_exposure"] / capital, 6) == weight, "invalid_weight")
    caps = diag["also_zero_caps"]
    require(set(diag) == {"target_notional", "existing_same_direction_exposure",
                         "existing_same_direction_weight", "also_zero_caps"}
            and isinstance(caps, list) and caps == [key for key in CAPS if key in caps], "invalid_zero_caps")
    requested = number(meta["requested_quantity"], positive=True)
    require(requested == number(sizing["requested_units"]) == number(metrics["requested_quantity"]),
            "inconsistent_request")
    return {**diag, "requested_quantity": requested}


def verify_journey(row, detail, expected):
    event = row["payload"]
    stage = detail["stage_events"]["order_submission"]
    for part in (detail, stage):
        for key in ("journey_id", "tenant_id", "environment"):
            require(part[key] == event[key], "journey_scope")
        require(part["persona_id"] == event["authority_refs"]["persona_id"]
                and part["side"].lower() == "buy" and part["symbol"] == identifier(event["symbol"]),
                "journey_owner")
    ids = detail["identifiers"]
    for key in ("binding_id", "signal_id"):
        require(ids[key] == [event[key]] and stage[key] == event[key], "journey_identity")
    require(ids["persona_id"] == [event["authority_refs"]["persona_id"]]
            and detail["persona_is_probe"] is False and detail["read_state"] == "formal"
            and detail["flags"]["rejected"] is False
            and detail["stages"]["risk_evaluation"]["status"] == "skipped"
            and detail["status"] == "no_order" and detail.get("filled_quantity") in (None, 0)
            and not any(ids.get(key) or detail.get(key) for key in ORDER_IDS)
            and detail["stages"]["order_submission"]["status"] == "skipped", "journey_status")
    require(stage["stage"] == "order_submission" and stage["stage_status"] == "skipped"
            and stage["event_type"] == event["event_type"] and stage["source_mode"] == "live"
            and stage["accepted_live"] is True and stage["submitted_to_broker"] is False
            and stage["decision_status"] == "no_order" and stage["order_status"] == "not_submitted"
            and stage["risk_status"] == "skipped" and stage["source_offset"] == row["ingested_seq"]
            and number(stage["requested_quantity"]) == expected["requested_quantity"]
            and stage["source_event_id"] == stage["canonical_event_id"] == event["event_id"]
            and probe.timestamp(stage["occurred_at"]) == probe.timestamp(event["created_at"])
            and number(stage["quantity"]) == 0 and no_order_fields(stage), "journey_source")
    for part in (stage, detail["outcome"]):
        require(part["reason_code"] == TARGET and part["reason_detail"] == expected
                and all(probe.number(part["reason_detail"][key]) for key in expected if key != "also_zero_caps"),
                "journey_sizing")
    require(detail["outcome"]["kind"] == "no_trade" and all(
        name not in detail["stage_events"]
        and detail["stages"].get(name, {}).get("status") in (None, "pending", "skipped", "not_applicable")
        for name in DOWNSTREAM), "journey_execution")


def audit(batch, *, now=None):
    pending, failed, rejections = [], [], []
    result = {"pending": pending, "failed": failed, "rejections": rejections, "first": None}
    try:
        rows = snapshot(batch, pending, now or datetime.now(timezone.utc))
        result.update(deploy_run=batch["deploy_run"], switch_at=batch["manifest"]["deployedAt"],
                      through=batch["scope"]["through"], rows=len(rows),
                      backend_sha=batch["manifest"]["bffCommit"],
                      persona_rows={pid: sum(row["payload"]["authority_refs"]["persona_id"] == pid
                                             for row in rows) for pid in PERSONAS})
    except EvidenceGap as exc:
        pending.append(str(exc))
        rows = []
    except INVALID:
        pending.append("invalid_snapshot")
        rows = []

    first = None
    for row in rows:
        event = row["payload"]
        meta = event["metadata"]
        kind = event["event_type"]
        single_name = False
        if kind == "order_rejection":
            reasons = [part.get(key) for part in (event, meta)
                       for key in ("reject_reason", "risk_reason", "reason", "broker_submission_status", "reason_code")]
            single_name = LIMIT in reasons
            if not single_name and not meta.get("reject_reason"):
                pending.append("missing_rejection_reason:" + event["event_id"])
        try:
            sample = submission(event, batch.get("positions", {}), single_name)
        except EvidenceGap as exc:
            pending.append(str(exc) + ":" + event["event_id"])
            continue
        except INVALID:
            pending.append("submission_evidence_missing_or_invalid:" + event["event_id"])
            continue
        if sample is None:
            continue
        if single_name:
            rejections.append(sample)
        if not sample["reached_buy"]:
            continue
        if has_order_or_rejection(event):
            reason = "single_name_rejection" if single_name else kind
            failed.append("at_target_" + reason + ":" + event["event_id"])
        if first is None:
            first = row
            result["first"] = sample

    if first is None:
        pending.append("no_natural_reached_buy")
    elif not has_order_or_rejection(first["payload"]):
        event = first["payload"]
        for row in rows:
            other = row["payload"]
            if (row is first or (other["journey_id"] != event["journey_id"]
                                 and other["signal_id"] != event["signal_id"])):
                continue
            if has_order_or_rejection(other):
                failed.append("paired_" + other["event_type"] + ":" + other["event_id"])
            elif not (other["metadata"].get("duplicate_retry") is True and is_noop_order(other)):
                pending.append("ambiguous_submission:" + other["event_id"])
        try:
            expected = verify_no_trade(event, result["first"])
            detail = probe.binding.data(batch["journeys"][event["journey_id"]])
            verify_journey(first, detail, expected)
            result["first"].update(reason_detail=expected, source_event_id=event["event_id"],
                                   order_status="not_submitted", journey_status="no_order",
                                   ingested_seq=first["ingested_seq"], reason_code=TARGET)
            if not failed and not pending:
                result["first"].update(orders=0, rejections=0, fills=0)
        except EvidenceGap as exc:
            pending.append(str(exc))
        except INVALID:
            pending.append("missing_or_invalid_first_journey")
    verdict = "failed" if failed else "pending" if pending else "passed"
    return dict(result, verdict=verdict, exit_code={"failed": 1, "pending": 77, "passed": 0}[verdict])


def unique_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate_json_key")
    return obj


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_SIGNAL_PAYLOAD_BYTES + 1)
        require(len(raw) <= MAX_SIGNAL_PAYLOAD_BYTES, "input_limit")
        batch = json.loads(raw, object_pairs_hook=unique_object)
    except (OSError, ValueError, RecursionError):
        batch = {}
    report = audit(batch)
    print(json.dumps(report, allow_nan=False, sort_keys=True))
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
