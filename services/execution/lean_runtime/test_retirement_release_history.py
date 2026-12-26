"""Offline release-time proof through the production retirement report and CLI."""
from copy import deepcopy
from datetime import datetime
import io
import json
from unittest.mock import Mock

import pytest

from services.execution.lean_runtime import paper_signal_producer as psp
from services.execution.lean_runtime.test_intraday_settlement import _retained_order, _retirement_inputs
from services.trade_journey.hosted_lifecycle_probe import AsyncpgTelemetrySource
from services.trade_journey.test_hosted_lifecycle_probe import (  # noqa: F401 - fixtures
    _insert_signal_rows, signal_db, signal_pg_dsn,
)

DID = "dec-retired-sell-2330"
SID = "sig-retired-sell-2330"
RELEASE = "2026-12-02T23:37:00Z"
LATER = "2026-12-03T05:30:00Z"
SINCE = "2026-12-02T10:00:00Z"


def _case():
    event = _retained_order(reason_code="position_already_closed")
    bindings, stores, runtime = _retirement_inputs(events=[])
    stores["middle"] = type(stores["rb-new"])()
    records = stores["rb-old"].records
    worker = Mock(return_value=runtime)

    def report():
        return psp.retirement_acceptance_report(
            bindings, stores.__getitem__, worker, history=lambda _: {SID: [event]},
            now=psp.parse_ts("2026-12-14T00:00:00Z"), since=psp.parse_ts(SINCE),
        )

    return report, bindings, records, event, worker


@pytest.mark.parametrize("clock", ["operator", "market"])
@pytest.mark.parametrize("start,end,expected", [
    (LATER, None, 77),               # latest pause cannot prove the earlier state
    (RELEASE, None, 1),              # inclusive pause
    (RELEASE, LATER, 1),             # even if now resumed
    ("2026-12-02T23:00:00Z", RELEASE, 0),  # exclusive resume
])
def test_release_pause_intervals(clock, start, end, expected):
    report, (dest, _), _, event, _ = _case()
    dest["status"] = "active" if end else "paused"
    meta = dest["metadata"]
    if clock == "operator":
        meta["operator_pause_window"] = dict(reason_code="operator_requested_pause", paused_at=start, resumed_at=end)
        meta["session_admission"] = dict(paused_at=None, resumed_at=end)
    else:
        meta["session_admission"] = dict(reason_code="market_input_stale", observed_at=start, resumed_at=end,
                                         source_event_time="2026-11-29T00:00:00Z")
    result = report()
    assert result["exit_code"] == expected, result
    assert result["decisions"][0]["event_id"] == event["event_id"]
    if expected == 77:
        assert result["waiting"] == ["release_admission_unknown:" + DID]
    if expected == 1:
        assert result["failures"] == ["released_while_successor_paused:" + DID]


@pytest.mark.parametrize("missing", ["released_at", "admission", "worker", "snapshot"])
def test_unproven_release_still_reports_retained_order_and_missing_original(missing):
    report, (dest, _), records, event, worker = _case()
    if missing == "released_at":
        del records[DID + psp.ENQUEUED_RECORD_SUFFIX]["released_at"]
    elif missing == "snapshot":
        del records[DID + psp.SETTLEMENT_RECORD_SUFFIX]["release_binding"]
    elif missing == "worker":
        worker.return_value = None
    else:
        del dest["metadata"]["session_admission"]
    gap = {"released_at": "release_time_missing", "admission": "release_admission_unknown",
           "worker": "release_worker_missing", "snapshot": "release_snapshot_missing"}[missing] + ":" + DID
    result = report()
    assert result["exit_code"] == 77 and result["waiting"] == [gap]
    assert result["decisions"][0]["observed_quantity"] == 0
    assert "no_trade_reason" not in result["decisions"][0]
    event.pop("quantity")
    event["metrics"].update(requested_quantity=0, fill_quantity=0)
    result = report()
    assert result["waiting"] == [gap, "runtime_quantity_not_retained:" + DID]
    assert result["decisions"][0]["event_reason"] == "position_already_closed"


@pytest.mark.parametrize("field", ["tenant_id", "persona_id", "binding_id", "runtime_id", "capital_pool_id",
                                   "deployment_mode", "artifact_version", "effective_at"])
def test_marker_must_agree_with_snapshot_and_binding(field):
    report, _, records, _, worker = _case()
    records[DID + psp.SETTLEMENT_RECORD_SUFFIX]["release_binding"][field] = "different"
    assert report()["failures"] == ["release_lineage:" + DID]
    worker.assert_not_called()


@pytest.mark.parametrize("problem", ["wrong_parent", "non_forward", "cross_tenant", "cycle", "fork",
                                     "too_early", "late_effective", "wrong_marker", "retired_at_release", None])
def test_multiple_cutovers_before_release_and_another_after_it(problem):
    report, bindings, records, _, worker = _case()
    dest, source = bindings
    middle = dict(source, binding_id="middle", effective_at=SINCE, retired_at="2026-12-02T10:30:00Z",
                  metadata={"replacement_kind": "forward", "replacement_parent_binding_id": "rb-old"})
    source["replacement_binding_id"] = "middle"
    dest["metadata"]["replacement_parent_binding_id"] = "middle"
    dest.update(status="retired", retired_at=LATER, replacement_binding_id="tail",
                effective_at=middle["retired_at"])
    tail = dict(dest, binding_id="tail", effective_at=LATER, retired_at=None, replacement_binding_id=None,
                status="paused", metadata={"replacement_kind": "forward", "replacement_parent_binding_id": "rb-new"})
    bindings.extend([middle, tail])
    if problem == "wrong_parent":
        dest["metadata"]["replacement_parent_binding_id"] = "other"
    elif problem == "non_forward":
        middle["metadata"]["replacement_kind"] = "rollback"
    elif problem == "cross_tenant":
        middle["metadata"]["tenant_id"] = "other"
    elif problem == "cycle":
        middle["replacement_binding_id"] = "rb-old"
    elif problem == "fork":
        bindings.append(dict(tail, binding_id="fork", metadata=middle["metadata"]))
    elif problem == "too_early":
        records[DID + psp.ENQUEUED_RECORD_SUFFIX]["released_at"] = "2026-12-02T10:15:00Z"
    elif problem == "late_effective":
        dest["effective_at"] = LATER
    elif problem == "wrong_marker":
        records[DID + psp.ENQUEUED_RECORD_SUFFIX]["released_to_binding_id"] = "tail"
    elif problem == "retired_at_release":
        dest["retired_at"] = RELEASE
    records[DID + psp.SETTLEMENT_RECORD_SUFFIX]["release_binding"] = psp.PaperSignalProducer._lifecycle_binding(dest)
    result = report()
    if problem:
        assert result["failures"] == ["release_lineage:" + DID], result
        worker.assert_not_called()
    else:
        assert result["exit_code"] == 0, result
        assert "release_lineage_reason" not in result["decisions"][0]
        worker.assert_called_once_with("rt-qinghe", "rb-new")
        assert result["decisions"][0]["released_to_binding_id"] == "rb-new"


def test_wrong_worker_cannot_supply_missing_quantity_or_hide_the_original():
    report, _, _, event, worker = _case()
    worker.return_value["binding_lookup"]["binding_id"] = "tail"
    worker.return_value["paper_state"]["recent_order_events"] = [deepcopy(event)]
    event.pop("quantity")
    result = report()
    assert result["failures"] == ["runtime_identity:" + DID]
    assert result["waiting"] == ["runtime_quantity_not_retained:" + DID]
    assert "quantity" not in result["decisions"][0]


def test_cli_five_superseded_four_settled_with_only_the_latest_worker(monkeypatch, capsys):
    """#8396 and #8399 receipt shapes in one read. All identities here are local."""
    (dest, source), stores, _ = _retirement_inputs(events=[])
    dest.update(status="retired", retired_at="2026-12-09T10:00:00Z", replacement_binding_id="tail")
    dest["metadata"]["session_admission"] = dict(reason_code="market_input_stale", observed_at=LATER)
    tail = dict(dest, binding_id="tail", effective_at=dest["retired_at"], retired_at=None,
                replacement_binding_id=None, status="active", artifact_version="v3",
                metadata={"replacement_kind": "forward", "replacement_parent_binding_id": "rb-new"})
    details = {b["binding_id"]: b for b in (source, dest, tail)}
    stores["tail"] = type(stores["rb-new"])()
    records = stores["rb-old"].records
    template = {k[len(DID):]: v for k, v in records.items() if k.startswith(DID)}
    records.clear()
    rows = []
    for n, seq in enumerate((14240056, 14240064, 14418493, 14446061)):
        hold = n >= 2
        old, new, day = (dest, tail, "2026-12-09") if hold else (source, dest, "2026-12-02")
        bid = old["binding_id"]
        did, sid = f"decision-{n}", f"signal-{n}"
        batch = deepcopy(template)
        pending = batch[psp.PENDING_RECORD_SUFFIX]
        pending["decision_id"] = did
        pending["decision_out"].update(signal_id=sid, decision_id=did)
        pending["plan"].update(execution_target_bar_start=day + "T01:00:00Z", expires_at=day + "T23:55:00Z")
        batch[psp.DECISION_JOURNEY_SUFFIX] = dict(journey_id=f"journey-{n}", binding=old)
        settled = batch[psp.SETTLEMENT_RECORD_SUFFIX]
        settled.update(retired_binding_id=bid, retired_at=old["retired_at"], replacement_binding_id=new["binding_id"],
                       release_binding=psp.PaperSignalProducer._lifecycle_binding(new))
        settled["fill"].update(bar_start=day + "T01:00:00Z", price_observed_at=day + "T08:00:00Z")
        batch[psp.ENQUEUED_RECORD_SUFFIX].update(decision_id=did, released_to_binding_id=new["binding_id"],
                                               released_at=day + "T23:37:00Z")
        stores[bid].records[psp.index_slot_id(bid, day, n % 2)] = {"decision_id": did}
        stores[bid].records.update({did + k: v for k, v in batch.items()})
        event = _retained_order(signal_id=sid, decision_id=did, journey_id=f"journey-{n}",
                                noop_reason="hold_signal" if hold else None,
                                reason_code="no_feasible_instrument" if hold else "position_already_closed")
        event.update(binding_id=new["binding_id"], event_id=f"event-{n}", created_at=day + "T23:37:01Z")
        event.pop("quantity")
        event["metrics"]["requested_quantity"] = 0
        rows.append(dict(ingested_seq=seq, event_id=event["event_id"], event_type=event["event_type"], payload=event))
    for n in range(5):
        did = f"superseded-{n}"
        records[psp.index_slot_id("rb-old", "2026-12-02", n + 2)] = {"decision_id": did}
        records[did + psp.PENDING_RECORD_SUFFIX] = {"plan": {"execution_target_bar_start": LATER}}
        records[did + psp.SETTLEMENT_RECORD_SUFFIX] = dict(status=psp.STATUS_EXPIRED, fill=None,
            reason="superseded_by_publication", retired_binding_id="rb-old")

    requests = []

    def read(req, timeout):
        assert req.get_method() == "GET"
        url = req.full_url
        requests.append(url)
        if "desired-state?" in url:
            payload = {"bindings": [tail], "excluded": [source, dest]}
        elif "/api/runtime-bindings/" in url:
            payload = details[url.rsplit("/", 1)[-1]]
        elif url.endswith("/api/fleet/state"):
            payload = dict(reconciler="paper_fleet_reconciler", is_leader=True, reconciler_id="test", fence_token=1,
                           workers=[dict(binding_id="tail", runtime_id="rt-qinghe", port=8042, pid=42,
                                         status="running", started_at=tail["effective_at"], fence_token=1)])
        else:
            assert url == "http://fleet:8042/api/runtime/state"
            payload = dict(runtime_id="rt-qinghe", runtime_package="paper_execution_runtime", runtime_mode="paper",
                           binding_lookup=dict(binding_id="tail", status="active", capital_pool_id="pool-qinghe"),
                           paper_state={"recent_order_events": []})
        return io.BytesIO(json.dumps(payload).encode())

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 12, 14, tzinfo=tz)

    scopes = []

    async def snapshot_signals(self, signal_ids):
        scopes.append(list(signal_ids))
        return rows

    monkeypatch.setenv("ACCEPTANCE_RETIREMENTS_SINCE", SINCE)
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_URL", "http://manager")
    monkeypatch.setenv("PANTHEON_PAPER_FLEET_RECONCILER_URL", "http://fleet")
    monkeypatch.setenv("SIGNAL_STORE_URL", "private-config")
    monkeypatch.setenv("TELEMETRY_DB_DSN", "private-config")
    monkeypatch.setattr(psp, "datetime", Clock)
    monkeypatch.setattr(psp, "_redis_store_factory", lambda _: stores.__getitem__)
    monkeypatch.setattr("urllib.request.urlopen", read)
    monkeypatch.setattr(AsyncpgTelemetrySource, "snapshot_signals", snapshot_signals)
    status = psp.retirement_acceptance_main()
    output = capsys.readouterr().out
    result = json.loads(output)
    assert "private-config" not in output
    assert scopes == [[f"signal-{n}" for n in range(4)]]
    assert status == 1 and result["exit_code"] == 1, result
    assert len(result["decisions"]) == 9
    assert sum(r["reason"] == "superseded_by_publication" for r in result["decisions"]) == 5
    settled = [r for r in result["decisions"] if r["outcome"] == "settled"]
    assert [r["event_reason"] for r in settled] == ["position_already_closed"] * 2 + ["hold_signal"] * 2
    assert all("quantity" not in r and "no_trade_reason" not in r for r in settled)
    assert result["failures"] == ["runtime_outcome:decision-2", "runtime_outcome:decision-3"]
    assert sorted(result["waiting"]) == sorted(
        [f"release_worker_missing:decision-{n}" for n in range(2)]
        + [f"release_admission_unknown:decision-{n}" for n in range(4)]
        + [f"runtime_quantity_not_retained:decision-{n}" for n in range(4)])
    assert requests.count("http://fleet:8042/api/runtime/state") == 1
    assert requests.count("http://fleet/api/fleet/state") == 3


@pytest.mark.parametrize("clock", [None, "2026-12-02T23:36:59Z", "2026-12-15T00:00:00Z"])
def test_event_requires_execution_clock_in_release_interval(clock):
    report, _, _, event, _ = _case()
    event["created_at"] = clock
    assert report()["failures"] == ["runtime_outcome:" + DID]


@pytest.mark.parametrize("conflict", [
    {"metadata": {"binding_id": "tail"}}, {"authority_refs": {"persona_id": "other"}},
    {"artifact_version": "other"}, {"metadata": {"tenant_id": "other"}},
])
def test_retained_envelope_cannot_mask_other_binding_or_persona(conflict):
    report, _, _, event, _ = _case()
    for key, value in conflict.items():
        if key == "metadata":
            event[key].update(value)
        else:
            event[key] = value
    assert report()["exit_code"] == 1


def test_hosted_metadata_identity_is_checked_even_when_snapshot_omits_tenant():
    report, (dest, source), records, _, _ = _case()
    for binding in (source, dest):
        for field in ("persona_id", "tenant_id"):
            binding.setdefault("metadata", {})[field] = binding.pop(field)
    snapshot = psp.PaperSignalProducer._lifecycle_binding(dest)
    assert "tenant_id" not in snapshot["metadata"]
    records[DID + psp.SETTLEMENT_RECORD_SUFFIX]["release_binding"] = snapshot
    assert report()["exit_code"] == 0
    dest["metadata"]["tenant_id"] = "other"
    assert report()["failures"] == ["release_lineage:" + DID]


@pytest.mark.parametrize("later,status,failures", [
    (None, 0, []),
    ({"metadata": {"noop_reason": "duplicate_signal_id"}}, 0, []),
    ({"event_type": "order_rejection"}, 1, ["runtime_rejection:" + DID]),
    ({"event_type": "paper_order_simulated"}, 1, ["runtime_outcome:" + DID]),
    ({"signal_id": "sig-conflict"}, 1, None),
])
def test_cli_reads_release_signals_across_the_first_telemetry_batch(
        signal_db, monkeypatch, capsys, later, status, failures):
    """2100 unrelated outcomes separate the original from anything recorded after it."""
    dsn, run = signal_db
    original = _retained_order(reason_code="position_already_closed")
    bindings, stores, runtime = _retirement_inputs(events=[])

    def row(event):
        return event["event_id"], event["event_type"], json.dumps(event)

    async def seed(conn):
        await conn.execute(
            "INSERT INTO telemetry_events (event_id, event_type, created_at, payload, ingested_seq) "
            "VALUES ($1, $2, now(), $3::jsonb, 0)", *row(original))
        if later is not None:
            event = deepcopy(original)
            event["event_id"] = "later"
            event["metadata"].update(later.get("metadata", {}))
            event.update({k: v for k, v in later.items() if k != "metadata"})
            await _insert_signal_rows(conn, [row(event)])

    run(seed)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 12, 14, tzinfo=tz)

    monkeypatch.setenv("ACCEPTANCE_RETIREMENTS_SINCE", SINCE)
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_URL", "http://manager")
    monkeypatch.setenv("SIGNAL_STORE_URL", "private-config")
    monkeypatch.setenv("TELEMETRY_DB_DSN", dsn)
    monkeypatch.setattr(psp, "datetime", Clock)
    monkeypatch.setattr(psp, "_redis_store_factory", lambda _: stores.__getitem__)
    monkeypatch.setattr(psp, "fetch_eligible_paper_bindings", lambda *_, **__: bindings)
    monkeypatch.setattr(psp, "_retirement_runtime", lambda *_: runtime)
    assert psp.retirement_acceptance_main() == status
    result = json.loads(capsys.readouterr().out)
    if failures is None:
        assert result["failure"] == "ProbeError"
    else:
        assert result["failures"] == failures, result


def _copy_release(records, did, slot):
    for key, value in list(records.items()):
        if key.startswith(DID):
            records[did + key[len(DID):]] = deepcopy(value)
    records[psp.index_slot_id("rb-old", "2026-12-02", slot)] = {"decision_id": did}
    records[did + psp.ENQUEUED_RECORD_SUFFIX]["decision_id"] = did
    records[did + psp.PENDING_RECORD_SUFFIX]["decision_out"].update(signal_id="sig-" + did, decision_id=did)


def _run_cli(monkeypatch, capsys, bindings, stores, runtime):
    scopes = []

    async def snapshot_signals(self, signal_ids):
        scopes.append(list(signal_ids))
        return []

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 12, 14, tzinfo=tz)

    monkeypatch.setenv("ACCEPTANCE_RETIREMENTS_SINCE", SINCE)
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_URL", "http://manager")
    monkeypatch.setenv("SIGNAL_STORE_URL", "private-config")
    monkeypatch.setenv("TELEMETRY_DB_DSN", "private-config")
    monkeypatch.setattr(psp, "datetime", Clock)
    monkeypatch.setattr(psp, "_redis_store_factory", lambda _: stores.__getitem__)
    monkeypatch.setattr(psp, "fetch_eligible_paper_bindings", lambda *_, **__: bindings)
    monkeypatch.setattr(psp, "_retirement_runtime", lambda *_: runtime)
    monkeypatch.setattr(AsyncpgTelemetrySource, "snapshot_signals", snapshot_signals)
    status = psp.retirement_acceptance_main()
    output = capsys.readouterr().out
    assert "private-config" not in output
    result = json.loads(output)
    assert status == result["exit_code"]
    return result, scopes


@pytest.mark.parametrize("mixed", [False, True])
def test_cli_fails_a_release_whose_signal_id_cannot_be_looked_up(monkeypatch, capsys, mixed):
    """A recent event alone must not pass a release that the history read cannot cover."""
    bindings, stores, runtime = _retirement_inputs(events=[_retained_order(reason_code="position_already_closed")])
    records = stores["rb-old"].records
    bad_did = "dec-invalid" if mixed else DID
    if mixed:
        _copy_release(records, bad_did, 1)
    records[bad_did + psp.PENDING_RECORD_SUFFIX]["decision_out"].update(signal_id=123, decision_id=bad_did)
    stores["rb-new"].completed_ids.add(123)
    bad_event = _retained_order(reason_code="position_already_closed", signal_id=123, decision_id=bad_did)
    runtime["paper_state"]["recent_order_events"].append(dict(bad_event, event_id="bad-event"))
    result, scopes = _run_cli(monkeypatch, capsys, bindings, stores, runtime)
    assert result["exit_code"] == 1
    assert result["failures"] == ["invalid_signal_id:" + bad_did], result
    assert scopes == ([[SID]] if mixed else [])


@pytest.mark.parametrize("missing_time", [False, True])
def test_cli_lineage_failures_preserve_other_decisions_and_history_scope(monkeypatch, capsys, missing_time):
    bindings, stores, runtime = _retirement_inputs(events=[_retained_order(reason_code="position_already_closed")])
    records = stores["rb-old"].records
    for slot, did in enumerate(("origin", "snapshot", "malformed"), 1):
        _copy_release(records, did, slot)
    records["origin" + psp.ENQUEUED_RECORD_SUFFIX]["decision_origin"] = {"binding_id": "private-config"}
    records["snapshot" + psp.SETTLEMENT_RECORD_SUFFIX]["release_binding"]["artifact_version"] = "private-config"
    records["malformed" + psp.ENQUEUED_RECORD_SUFFIX]["released_at"] = "private-config"
    if missing_time:
        del records[DID + psp.ENQUEUED_RECORD_SUFFIX]["released_at"]

    result, scopes = _run_cli(monkeypatch, capsys, bindings, stores, runtime)
    assert result["exit_code"] == 1
    assert scopes == [[SID]]
    assert result["waiting"] == (["release_time_missing:" + DID] if missing_time else [])
    assert result["failures"] == ["release_lineage:origin", "release_lineage:snapshot", "release_lineage:malformed"]
    normal, *failed = result["decisions"]
    assert normal["decision_id"] == DID and "release_lineage_reason" not in normal
    if missing_time:
        assert normal["observed_quantity"] == 0 and "no_trade_reason" not in normal
    else:
        assert normal["quantity"] == 0 and normal["no_trade_reason"] == "position_already_closed"
    assert [(r["decision_id"], r["release_lineage_reason"]) for r in failed] == [
        ("origin", "inconsistent_release_records"), ("snapshot", "snapshot_mismatch"), ("malformed", "invalid_format"),
    ]


def _original_settlement(records, did, action):
    pending = records[did + psp.PENDING_RECORD_SUFFIX]
    pending.update(binding_id="rb-old", decision_id=did)
    pending["decision_out"].update(binding_id="rb-old", action=action)
    journey = records[did + psp.DECISION_JOURNEY_SUFFIX]
    journey["parked_at"] = pending["plan"]["decision_time"]
    fill = records[did + psp.SETTLEMENT_RECORD_SUFFIX]["fill"]
    records[did + psp.SETTLEMENT_RECORD_SUFFIX] = dict(deepcopy(pending), status="settled", fill=fill)
    records[did + psp.ENQUEUED_RECORD_SUFFIX] = {"decision_id": did, "enqueued": 1}


def _hold_order(**identity):
    event = _retained_order(noop_reason="hold_signal", reason_code="no_feasible_instrument",
                            extra_meta={"decision_status": "no_order"}, **identity)
    event["metrics"]["action"] = "hold_signal_noop"
    return event


def _mixed_scope():
    bindings, stores, runtime = _retirement_inputs(events=[])
    del bindings[0]["metadata"]["session_admission"]
    records = stores["rb-old"].records
    events = {}
    for slot, action in enumerate(("HOLD", "BUY", "BUY", "HOLD", "HOLD", "HOLD", "SELL", "SELL")):
        did = f"decision-{slot}"
        _copy_release(records, did, slot)
        pending = records[did + psp.PENDING_RECORD_SUFFIX]
        pending["decision_id"] = did
        pending["decision_out"]["action"] = action
        sid = pending["decision_out"]["signal_id"]
        journey = records[did + psp.DECISION_JOURNEY_SUFFIX]
        journey["journey_id"] = f"journey-{slot}"
        identity = dict(signal_id=sid, decision_id=did, journey_id=journey["journey_id"])
        if slot < 4:
            _original_settlement(records, did, action)
            if action == "HOLD":
                continue
            kind = "order_rejection" if slot == 1 else "paper_fill_simulated"
            event = _retained_order(event_type=kind, **identity)
            event.update(binding_id="rb-old", created_at="2026-12-02T08:01:00Z")
            if kind == "paper_fill_simulated":
                event.update(quantity=10)
                event["metrics"]["fill_quantity"] = 10
                event["metadata"].pop("order_status")
        elif action == "HOLD":
            stores["rb-new"].completed_ids.add(sid)
            event = _hold_order(**identity)
        else:
            del records[did + psp.ENQUEUED_RECORD_SUFFIX]["released_at"]
            continue
        event["event_id"] = f"event-{slot}"
        events[sid] = [event]
    history = Mock(return_value=events)
    worker = Mock(return_value=runtime)
    report = psp.retirement_acceptance_report(
        bindings, stores.__getitem__, worker, history=history,
        now=psp.parse_ts(LATER), since=psp.parse_ts(SINCE),
    )
    return report, history, worker


def test_mixed_original_settlements_hold_releases_and_unproven_sales():
    report, history, worker = _mixed_scope()
    assert report["exit_code"] == 77 and not report["failures"], report
    history.assert_called_once_with([f"sig-decision-{i}" for i in range(8)])
    worker.assert_called_once_with("rt-qinghe", "rb-new")
    rows = report["decisions"]
    assert [r["decision_id"] for r in rows] == [f"decision-{i}" for i in range(8)]
    assert all(r["record_scope"] == "original_binding" and "released_to_binding_id" not in r for r in rows[:4])
    assert [r["original_outcome"] for r in rows[:4]] == [
        "not_retained", "order_rejection", "paper_fill_simulated", "not_retained"]
    assert [r["event_id"] for r in rows[1:3]] == ["event-1", "event-2"]
    assert all(r["intentional_hold"] and r["observed_quantity"] == 0 for r in rows[4:6])
    assert all("quantity" not in r and "no_trade_reason" not in r for r in rows)
    assert sorted(report["waiting"]) == sorted(
        [f"release_admission_unknown:decision-{i}" for i in (4, 5)]
        + [f"{gap}:decision-{i}" for i in (6, 7)
           for gap in ("release_time_missing", "runtime_outcome_not_retained", "runtime_quantity_not_retained")])


@pytest.mark.parametrize("action", ["BUY", "SELL", "HOLD", None])
@pytest.mark.parametrize("quantity", [0, None])
def test_hold_noop_requires_original_hold_and_never_proves_execution(action, quantity):
    report, _, records, event, _ = _case()
    records[DID + psp.PENDING_RECORD_SUFFIX]["decision_out"]["action"] = action
    event.update(_hold_order())
    if quantity is None:
        event.pop("quantity")
    result = report()
    row, = result["decisions"]
    assert result["waiting"] == (["runtime_quantity_not_retained:" + DID] if quantity is None else [])
    assert "quantity" not in row and "no_trade_reason" not in row
    if action == "HOLD":
        assert result["exit_code"] == 77 and not result["failures"]
        assert row["intentional_hold"] and row.get("observed_quantity") == quantity
    else:
        assert result["exit_code"] == 1 and result["failures"] == ["runtime_outcome:" + DID]
        assert "intentional_hold" not in row


@pytest.mark.parametrize("change", [
    {"event_type": "paper_fill_simulated", "quantity": 10},
    {"metadata": {"resized_quantity": 0, "resized_at_submission": True}},
    {"metadata": {"noop_reason": "position_already_closed"}},
    {"metadata": {"order_status": "submitted"}},
    {"metrics": {"submitted_to_broker": True}},
    {"metrics": {"action": "SELL"}},
    {"metrics": {"fill_quantity": 1}},
    {"created_at": SINCE}, {"binding_id": "rb-old"}, {"decision_id": "other"},
    {"event_type": "order_rejection"}, {"quantity": 1}, {"quantity": False},
])
def test_original_hold_cannot_mask_conflicting_outcome(change):
    report, _, records, event, _ = _case()
    records[DID + psp.PENDING_RECORD_SUFFIX]["decision_out"]["action"] = "HOLD"
    event.update(_hold_order())
    for key, value in change.items():
        if isinstance(value, dict):
            event[key].update(value)
        else:
            event[key] = value
    result = report()
    assert result["exit_code"] == 1 and result["failures"]
    assert "intentional_hold" not in result["decisions"][0]


@pytest.mark.parametrize("original", [True, False])
def test_duplicate_outcome_still_fails_for_original_settlement_and_hold(original):
    bindings, stores, runtime = _retirement_inputs(events=[])
    records = stores["rb-old"].records
    event = _hold_order()
    if original:
        _original_settlement(records, DID, "HOLD")
        event.update(binding_id="rb-old", created_at="2026-12-02T08:01:00Z")
    else:
        records[DID + psp.PENDING_RECORD_SUFFIX]["decision_out"]["action"] = "HOLD"
    result = psp.retirement_acceptance_report(
        bindings, stores.__getitem__, lambda *_: runtime, now=psp.parse_ts(LATER), since=psp.parse_ts(SINCE),
        history=lambda _: {SID: [event, dict(event, event_id="different")]},
    )
    failure = "original_outcome_conflict" if original else "runtime_outcome"
    assert result["exit_code"] == 1 and result["failures"] == [failure + ":" + DID]
