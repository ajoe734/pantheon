"""Unit tests for Agora trading-room aggregate and decision-event queue.

Covers:
  - TradingRoomStore: upsert/get/list decision events, record trader decisions
  - Pydantic models field-aligned with v4 schemas
  - Router creation (smoke test)
  - Safety invariants: no_order_route_proof, no order routing
  - Regression: model_dump(exclude_none=True) passes v4 jsonschema
  - Regression: store rejects invalid no_order_route_proof (D1 invariant)
  - Regression: pagination token does not repeat previous page's last item
"""
from __future__ import annotations

import copy
import json
import os
import sys
import uuid

import pytest


from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from bff.agora.trading_room.store import TradingRoomStore, make_trading_room_store
from bff.agora.strategy_workshop import MemoryWorkshopStore
from bff.agora.trading_room.router import (
    TradingDecisionEvent,
    TradingRoomAggregate,
    QueueSummary,
    RiskSummary,
    TradingRoomStrategy,
    PendingEventCounts,
    ConfidenceAssessment,
    ProbabilityForecast,
    ExpectedValue,
    RationaleItem,
    RiskNote,
    InvalidationState,
    EvidenceRef,
    TraderDecisionRequest,
    GovernedIntentHandoffRequest,
    create_trading_room_router,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_event(
    event_kind: str = "entry",
    state: str = "pending_review",
    event_id: str | None = None,
    strategy_id: str = "strat-001",
) -> dict:
    return {
        "spec_version": "1.0",
        "decision_event_id": event_id or str(uuid.uuid4()),
        "tenant_id": "tenant-001",
        "user_id": "user-001",
        "event_kind": event_kind,
        "origin": "strategy_signal",
        "strategy_id": strategy_id,
        "strategy_spec_registry_id": "reg-001",
        "subject": {"symbol": "AAPL"},
        "state": state,
        "triggered_at": "2026-06-22T10:00:00Z",
        "confidence": {
            "value": 0.75,
            "basis": "model",
            "calibration_state": "calibrated",
            "sample_size": 120,
        },
        "probability": {
            "target_outcome": "breakout",
            "horizon": "5d",
            "value": 0.65,
            "ci_lower": 0.55,
            "ci_upper": 0.75,
        },
        "expected_value": {
            "horizon": "5d",
            "unit": "pct_return",
            "gross": 0.03,
            "cost": 0.001,
            "net": 0.029,
            "downside": -0.02,
        },
        "rationale": [
            {
                "claim": "Momentum signal crossed threshold",
                "confidence": 0.75,
                "evidence_refs": [],
            }
        ],
        "risk_notes": [
            {
                "severity": "watch",
                "domain": "market_risk",
                "summary": "Earnings release in 3 days",
            }
        ],
        "evidence_refs": [
            {
                "ref_type": "evidence_bundle",
                "ref_id": "evb-001",
                "summary": "Backtest pack",
            }
        ],
        "invalidation": {
            "conditions": ["price < 150", "VIX > 30"],
            "current_state": "valid",
            "last_checked_at": "2026-06-22T09:55:00Z",
        },
        "suggested_action": "enter",
        "no_order_route_proof": "agora_decision_support_only",
    }


def _make_intent(intent_id: str = "int-001") -> dict:
    return {
        "spec_version": "1.0",
        "intent_id": intent_id,
        "operator_id": "user-001",
        "metadata": {
            "tenant_id": "tenant-001",
            "user_id": "user-001",
            "decision": "approve",
            "human_decision_id": "hdl-001",
        },
        "intent_type": "entry_interest",
        "direction": "neutral",
        "subject": {"symbol": "AAPL", "strategy_ref": "strat-001"},
        "rationale": "Decision-support intent only",
        "linked_event_ids": ["evt-001"],
        "learning_eligible": True,
        "no_order_route_proof": "agora_intent_record_only",
        "expressed_at": "2026-06-22T10:00:00Z",
    }


def _make_handoff(
    *,
    intent_id: str = "int-001",
    handoff_id: str = "hof-001",
    requested_stage: str = "paper",
    handoff_type: str = "paper_execution_request",
    target_queue: str | None = None,
    state: str = "submitted",
) -> dict:
    body = {
        "spec_version": "1.0",
        "handoff_id": handoff_id,
        "intent_id": intent_id,
        "requested_stage": requested_stage,
        "handoff_type": handoff_type,
        "state": state,
        "strategy_id": "strat-001",
        "strategy_spec_registry_id": "reg-001",
        "requested_by": {"actor_type": "trader", "actor_ref": "user-001"},
        "evidence_refs": [{"ref_type": "evidence_bundle", "ref_id": "evb-001"}],
        "no_order_route_proof": "agora_request_only_no_order_route",
        "created_at": "2026-06-22T10:00:00Z",
        "action_proposal": {
            "action": "enter",
            "symbol": "AAPL",
            "direction": "neutral",
            "quantity": 10,
            "non_binding": True,
        },
    }
    if target_queue is not None:
        body["target_queue"] = target_queue
    return body


def _write_headers(idempotency_key: str = "idem-001") -> dict:
    return {
        "Authorization": "Bearer test",
        "If-Match": "*",
        "Idempotency-Key": idempotency_key,
        "X-Request-Id": f"req-{idempotency_key}",
    }


class _MemoryJsonOwnerStore:
    """In-memory stand-in for the Postgres JSON table under the real AgoraStore."""

    def __init__(self, **_kw) -> None:
        self.rows: dict = {}

    def put(self, record_id, payload):
        self.rows[record_id] = dict(payload)

    def insert_if_absent(self, record_id, payload, **_kw):
        if record_id in self.rows:
            return False, dict(self.rows[record_id])
        self.rows[record_id] = dict(payload)
        return True, dict(payload)

    def get(self, record_id):
        row = self.rows.get(record_id)
        return dict(row) if row is not None else None

    def list_all(self, **_kw):
        return [dict(r) for r in self.rows.values()]


def _lock_owner():
    from unittest import mock

    from services.agora.service import AgoraWriteService
    from services.agora.store import AgoraStore

    with mock.patch("services.agora.store.PostgresJsonOwnerStore", _MemoryJsonOwnerStore):
        return AgoraWriteService(store=AgoraStore(dsn="postgresql://test/none", bootstrap=False))


def _client(
    store: TradingRoomStore,
    *,
    user_id: str = "user-001",
    tenant_id: str = "tenant-001",
    workshop_store: MemoryWorkshopStore | None = None,
    allow_write: bool = True,
) -> TestClient:
    def _bff_error(status_code: int, code: object, message: str, reason: str, **kw) -> HTTPException:
        code_value = getattr(code, "value", code)
        return HTTPException(
            status_code=status_code,
            detail={"code": code_value, "message": message, "reason": reason, **kw},
        )

    def _extract_identity(_auth: str | None, session_cookie: str | None = None) -> dict:
        if not _auth and not session_cookie:
            raise _bff_error(401, "AUTH_REQUIRED", "Missing credentials", "no_credentials")
        return {"user_id": user_id, "tenant_id": tenant_id, "session_id": "session-001"}

    def _require_read_role(_identity: dict) -> None:
        pass

    def _require_write_role(_identity: dict) -> None:
        if not allow_write:
            raise _bff_error(403, "FORBIDDEN", "Write role required", "write_role_required")

    def _utc_now() -> str:
        return "2026-06-22T10:00:00Z"

    app = FastAPI()
    app.include_router(
        create_trading_room_router(
            extract_identity=_extract_identity,
            require_read_role=_require_read_role,
            require_write_role=_require_write_role,
            bff_error=_bff_error,
            utc_now=_utc_now,
            trading_room_store=store,
            workshop_store=workshop_store,
            decision_lock_owner=_lock_owner(),
        )
    )
    return TestClient(app)


def _seq_timestamp(offset_seconds: int) -> str:
    """Deterministic strictly-increasing ISO timestamp for pagination fixtures."""
    hour = 9 + offset_seconds // 3600
    minute = (offset_seconds % 3600) // 60
    second = offset_seconds % 60
    return f"2026-06-22T{hour:02d}:{minute:02d}:{second:02d}Z"


def _ready_workshop_store(
    *,
    user_id: str = "user-001",
    tenant_id: str = "tenant-001",
    workshop_id: str = "ws-ready-001",
    strategy_id: str = "strat-ready-001",
    strategy_version: str = "wv-ready-001",
) -> MemoryWorkshopStore:
    workshop_store = MemoryWorkshopStore()
    workshop_store.create_session({
        "workshop_id": workshop_id,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "strategy_id": strategy_id,
        "active_strategy_spec_registry_id": strategy_id,
        "selected_version_id": strategy_version,
        "status": "open",
    })
    workshop_store.create_readiness_assessment({
        "assessment_id": f"ready-{workshop_id}",
        "workshop_id": workshop_id,
        "strategy_id": strategy_id,
        "workshop_version_id": strategy_version,
        "strategy_spec_registry_id": strategy_id,
        "assessment_version": 1,
        "highest_ready_gate": "trading_room",
        "gates": [
            {"gate": "preliminary_research", "state": "ready", "requirements": []},
            {"gate": "full_validation", "state": "ready", "requirements": []},
            {"gate": "trading_room", "state": "ready", "requirements": []},
        ],
        "evidence_refs": [
            {
                "ref_type": "evidence_bundle",
                "ref_id": f"ev-{workshop_id}",
                "summary": "Ready workshop proof",
            }
        ],
        "assessed_at": "2026-06-22T09:59:00Z",
    })
    return workshop_store


def _computed_ready_workshop_store(
    *,
    user_id: str = "user-001",
    tenant_id: str = "tenant-001",
    workshop_id: str = "ws-computed-ready-001",
    strategy_id: str = "strat-computed-ready-001",
    strategy_version: str = "wv-computed-ready-001",
) -> MemoryWorkshopStore:
    workshop_store = MemoryWorkshopStore()
    workshop_store.create_session({
        "workshop_id": workshop_id,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "strategy_id": strategy_id,
        "active_strategy_spec_registry_id": strategy_id,
        "selected_version_id": strategy_version,
        "status": "open",
    })
    workshop_store.create_event({
        "workshop_id": workshop_id,
        "actor_type": "operator",
        "event_type": "message",
        "private_content_ref": "priv://computed-ready/event-1",
        "redacted_summary": "Winner branch strategy evidence captured.",
    })
    workshop_store.create_completeness_snapshot({
        "workshop_id": workshop_id,
        "strategy_version_id": strategy_version,
        "state_map_json": {
            "data_pit": "confirmed",
            "exit_invalidation": "confirmed",
            "entry_signal": "confirmed",
            "risk_constraints": "confirmed",
            "position_sizing": "confirmed",
            "universe_rule": "confirmed",
            "liquidity": "confirmed",
        },
        "blocking_items_json": [],
        "next_question_json": {},
    })
    return workshop_store


# ---------------------------------------------------------------------------
# Store tests
# ---------------------------------------------------------------------------

def test_store_upsert_and_get():
    store = make_trading_room_store()
    event = _make_event(event_id="evt-001")
    store.upsert_decision_event(event)
    result = store.get_decision_event("evt-001")
    assert result is not None
    assert result["decision_event_id"] == "evt-001"
    print("✅ store: upsert and get decision event")


def test_store_list_empty():
    store = make_trading_room_store()
    page = store.list_decision_events()
    assert page["items"] == []
    assert page["page_info"]["has_more"] is False
    assert page["page_info"]["page_size"] == 0
    print("✅ store: list returns empty on fresh store")


def test_store_list_filter_by_kind():
    store = make_trading_room_store()
    for kind in ("entry", "add", "reduce", "exit", "review"):
        store.upsert_decision_event(_make_event(event_kind=kind))
    page = store.list_decision_events(event_kind="entry")
    assert len(page["items"]) == 1
    assert page["items"][0]["event_kind"] == "entry"
    print("✅ store: list filters by event_kind")


def test_store_list_filter_by_state():
    store = make_trading_room_store()
    store.upsert_decision_event(_make_event(event_id="e1", state="pending_review"))
    store.upsert_decision_event(_make_event(event_id="e2", state="approaching"))
    page = store.list_decision_events(state="approaching")
    assert len(page["items"]) == 1
    assert page["items"][0]["state"] == "approaching"
    print("✅ store: list filters by state")


def test_store_record_trader_decision_approve():
    store = make_trading_room_store()
    event = _make_event(event_id="evt-approve", state="pending_review")
    store.upsert_decision_event(event)
    store.record_trader_decision("evt-approve", {
        "decision_record_id": "rec-001",
        "decision": "approve",
        "decided_at": "2026-06-22T10:05:00Z",
    })
    updated = store.get_decision_event("evt-approve")
    assert updated["state"] == "decided"
    assert updated["decision_state"] == "approved_by_trader"
    print("✅ store: approve decision transitions event to decided/approved_by_trader")


def test_store_record_trader_decision_reject():
    store = make_trading_room_store()
    event = _make_event(event_id="evt-reject", state="pending_review")
    store.upsert_decision_event(event)
    store.record_trader_decision("evt-reject", {
        "decision_record_id": "rec-002",
        "decision": "reject",
        "decided_at": "2026-06-22T10:06:00Z",
    })
    updated = store.get_decision_event("evt-reject")
    assert updated["state"] == "decided"
    assert updated["decision_state"] == "rejected_by_trader"
    print("✅ store: reject decision transitions event to decided/rejected_by_trader")


def test_store_record_trader_decision_defer():
    store = make_trading_room_store()
    event = _make_event(event_id="evt-defer", state="pending_review")
    store.upsert_decision_event(event)
    store.record_trader_decision("evt-defer", {
        "decision_record_id": "rec-003",
        "decision": "defer",
        "decided_at": "2026-06-22T10:07:00Z",
    })
    updated = store.get_decision_event("evt-defer")
    assert updated["decision_state"] == "deferred"
    print("✅ store: defer decision transitions to deferred")


def test_store_intent_upsert_and_get():
    store = make_trading_room_store()
    intent = _make_intent("int-001")
    store.upsert_intent(intent)
    result = store.get_intent("int-001")
    assert result is not None
    assert result["intent_id"] == "int-001"
    assert result["no_order_route_proof"] == "agora_intent_record_only"
    assert store.get_intent_state("int-001") == "draft"
    print("✅ store: upsert and get trading intent")


def test_store_get_missing_returns_none():
    store = make_trading_room_store()
    assert store.get_decision_event("nonexistent") is None
    assert store.get_intent("nonexistent") is None
    print("✅ store: get missing returns None")


# ---------------------------------------------------------------------------
# Pydantic model tests
# ---------------------------------------------------------------------------

def test_trading_decision_event_model():
    event = _make_event(event_id="evt-model")
    model = TradingDecisionEvent(**event)
    assert model.no_order_route_proof == "agora_decision_support_only"
    assert model.event_kind == "entry"
    assert model.state == "pending_review"
    assert model.confidence.value == 0.75
    assert model.probability.value == 0.65
    assert model.expected_value.net == 0.029
    assert len(model.rationale) == 1
    assert len(model.risk_notes) == 1
    assert len(model.evidence_refs) == 1
    assert model.invalidation.current_state == "valid"
    print("✅ model: TradingDecisionEvent validates all required fields")


def test_trading_decision_event_no_order_route_proof_is_const():
    """no_order_route_proof must be 'agora_decision_support_only' always."""
    event = _make_event()
    model = TradingDecisionEvent(**event)
    assert model.no_order_route_proof == "agora_decision_support_only"
    print("✅ model: no_order_route_proof is always agora_decision_support_only")


def test_trading_room_aggregate_model():
    now = "2026-06-22T10:00:00Z"
    agg = TradingRoomAggregate(
        spec_version="1.0",
        user_scope_ref="operator:user-001",
        strategies=[],
        queue_summary=QueueSummary(entry=2, add=1, reduce=0, exit=0, review=3),
        top_decision_events=[],
        position_summaries=[],
        risk_summary=RiskSummary(state="normal"),
        snapshot_at=now,
        data_cutoff=now,
    )
    assert agg.queue_summary.entry == 2
    assert agg.risk_summary.state == "normal"
    print("✅ model: TradingRoomAggregate validates required fields")


def test_confidence_and_probability_are_distinct():
    """SD D4: confidence ≠ probability — both must carry their own fields."""
    event = _make_event()
    model = TradingDecisionEvent(**event)
    assert hasattr(model.confidence, "basis")
    assert hasattr(model.confidence, "calibration_state")
    assert hasattr(model.probability, "target_outcome")
    assert hasattr(model.probability, "horizon")
    print("✅ model: confidence and probability are distinct field groups")


def test_ev_gross_cost_net_downside():
    """SD D4: EV must carry gross, cost, net, downside."""
    event = _make_event()
    model = TradingDecisionEvent(**event)
    ev = model.expected_value
    assert ev.gross == 0.03
    assert ev.cost == 0.001
    assert ev.net == 0.029
    assert ev.downside == -0.02
    print("✅ model: expected_value carries gross/cost/net/downside")


def test_all_event_kinds_accepted():
    """All five event_kind values must be accepted."""
    for kind in ("entry", "add", "reduce", "exit", "review"):
        model = TradingDecisionEvent(**_make_event(event_kind=kind))
        assert model.event_kind == kind
    print("✅ model: all five event_kind values accepted")


def test_trader_decision_request():
    req = TraderDecisionRequest(decision="approve", rationale="looks good")
    assert req.decision == "approve"
    print("✅ model: TraderDecisionRequest validates")


def test_governed_intent_handoff_no_order_route_proof():
    """GovernedIntentHandoff.no_order_route_proof must be agora_request_only."""
    req = GovernedIntentHandoffRequest(
        handoff_id="hof-001",
        intent_id="int-001",
        requested_stage="paper",
        handoff_type="paper_execution_request",
        state="submitted",
        strategy_id="strat-001",
        strategy_spec_registry_id="reg-001",
        requested_by={"actor_type": "trader", "actor_ref": "user-001"},
        evidence_refs=[],
        no_order_route_proof="agora_request_only_no_order_route",
        created_at="2026-06-22T10:00:00Z",
    )
    assert req.no_order_route_proof == "agora_request_only_no_order_route"
    print("✅ model: GovernedIntentHandoff no_order_route_proof validated")


# ---------------------------------------------------------------------------
# AG-BE-TR-002: governed TradingIntent / handoff route semantics
# ---------------------------------------------------------------------------

def test_approve_decision_persists_schema_valid_trading_intent():
    import jsonschema

    store = make_trading_room_store()
    store.upsert_decision_event(_make_event(event_id="evt-approve-intent"))
    client = _client(store)

    resp = client.post(
        "/bff/agora/trading-room/decision-events/evt-approve-intent/decisions",
        headers=_write_headers("idem-decision-001"),
        json={"decision": "approve", "rationale": "Approve as non-binding intent"},
    )
    assert resp.status_code == 201, resp.text
    intent_id = resp.json()["data"]["intent_ref"]
    assert intent_id

    intent = store.get_intent(intent_id)
    assert intent is not None
    assert intent["no_order_route_proof"] == "agora_intent_record_only"
    assert store.get_intent_state(intent_id) == "draft"
    with open(_TRADING_INTENT_SCHEMA_PATH) as f:
        schema = json.load(f)
    jsonschema.validate(intent, schema)
    print("✅ route: approve decision persists schema-valid TradingIntent without order route")


def test_decision_requires_idempotency_key():
    store = make_trading_room_store()
    store.upsert_decision_event(_make_event(event_id="evt-no-idem"))
    client = _client(store)

    headers = _write_headers("unused")
    headers.pop("Idempotency-Key")
    resp = client.post(
        "/bff/agora/trading-room/decision-events/evt-no-idem/decisions",
        headers=headers,
        json={"decision": "approve"},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["reason"] == "missing_idempotency_key"
    print("✅ route: decision write requires Idempotency-Key")


def test_submit_handoff_paper_persists_request_only_record():
    import jsonschema

    store = make_trading_room_store()
    store.upsert_intent(_make_intent("int-paper"))
    client = _client(store)

    resp = client.post(
        "/bff/agora/trading-intents/int-paper/handoffs",
        headers=_write_headers("idem-handoff-paper"),
        json=_make_handoff(intent_id="int-paper", handoff_id="hof-paper"),
    )
    assert resp.status_code == 202, resp.text
    data = resp.json()["data"]
    assert data["requested_stage"] == "paper"
    assert data["target_queue"] == "paper_execution"
    assert data["state"] == "submitted"
    assert data["no_order_route_proof"] == "agora_request_only_no_order_route"

    handoff = store.get_handoff("hof-paper")
    assert handoff is not None
    assert handoff["state"] == "submitted"
    assert handoff["target_queue"] == "paper_execution"
    assert handoff["paper_execution"]["owner"]["tenant_id"] == "tenant-001"
    assert handoff["paper_execution"]["order"] == {
        "symbol": "AAPL",
        "action": "enter",
        "side": "buy",
        "quantity": 10.0,
        "quantity_type": "SHARES",
        "order_type": "market",
    }
    assert handoff["paper_execution"]["decision_lock_ref"] == "hdl-001"
    assert store.get_intent_state("int-paper") == "submitted"
    with open(_GOVERNED_HANDOFF_SCHEMA_PATH) as f:
        schema = json.load(f)
    jsonschema.validate(handoff, schema)
    print("✅ route: paper handoff persists request-only governed handoff")


def test_canary_and_live_handoffs_are_promotion_review_request_only():
    for stage in ("canary", "live"):
        store = make_trading_room_store()
        intent_id = f"int-{stage}"
        handoff_id = f"hof-{stage}"
        store.upsert_intent(_make_intent(intent_id))
        client = _client(store)

        resp = client.post(
            f"/bff/agora/trading-intents/{intent_id}/handoffs",
            headers=_write_headers(f"idem-handoff-{stage}"),
            json=_make_handoff(
                intent_id=intent_id,
                handoff_id=handoff_id,
                requested_stage=stage,
                handoff_type="promotion_review_request",
            ),
        )
        assert resp.status_code == 202, resp.text
        data = resp.json()["data"]
        assert data["requested_stage"] == stage
        assert data["handoff_type"] == "promotion_review_request"
        assert data["target_queue"] == "promotion_review"
        assert data["no_order_route_proof"] == "agora_request_only_no_order_route"
    print("✅ route: canary/live handoffs are promotion-review requests only")


def test_handoff_rejects_mismatched_stage_type():
    store = make_trading_room_store()
    store.upsert_intent(_make_intent("int-mismatch"))
    client = _client(store)

    resp = client.post(
        "/bff/agora/trading-intents/int-mismatch/handoffs",
        headers=_write_headers("idem-handoff-mismatch"),
        json=_make_handoff(
            intent_id="int-mismatch",
            handoff_id="hof-mismatch",
            requested_stage="paper",
            handoff_type="promotion_review_request",
        ),
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["reason"] == "stage_handoff_type_mismatch"
    print("✅ route: handoff rejects stage/type mismatch")


def test_handoff_requires_idempotency_key():
    store = make_trading_room_store()
    store.upsert_intent(_make_intent("int-no-idem"))
    client = _client(store)

    headers = _write_headers("unused")
    headers.pop("Idempotency-Key")
    resp = client.post(
        "/bff/agora/trading-intents/int-no-idem/handoffs",
        headers=headers,
        json=_make_handoff(intent_id="int-no-idem", handoff_id="hof-no-idem"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["reason"] == "missing_idempotency_key"
    print("✅ route: handoff write requires Idempotency-Key")


def test_withdraw_marks_pending_handoff_withdrawn():
    store = make_trading_room_store()
    store.upsert_intent(_make_intent("int-withdraw"))
    client = _client(store)

    submit = client.post(
        "/bff/agora/trading-intents/int-withdraw/handoffs",
        headers=_write_headers("idem-handoff-withdraw"),
        json=_make_handoff(intent_id="int-withdraw", handoff_id="hof-withdraw"),
    )
    assert submit.status_code == 202, submit.text

    withdraw = client.post(
        "/bff/agora/trading-intents/int-withdraw/withdraw",
        headers=_write_headers("idem-withdraw"),
    )
    assert withdraw.status_code == 200, withdraw.text
    data = withdraw.json()["data"]
    assert data["state"] == "withdrawn"
    assert data["withdrawn_handoff_ids"] == ["hof-withdraw"]
    assert store.get_intent_state("int-withdraw") == "withdrawn"
    assert store.get_handoff("hof-withdraw")["state"] == "withdrawn"
    print("✅ route: withdraw marks pending governed handoff withdrawn")


# ---------------------------------------------------------------------------
# AG-BE-DYNUI-001: V11 Trading Room workspace proposals and workspace routes
# ---------------------------------------------------------------------------

def _workspace_schema_validate(payload: dict) -> None:
    import jsonschema
    from pathlib import Path

    schema_path = Path(_WORKSPACE_SCHEMA_PATH).resolve()
    with schema_path.open() as f:
        schema = json.load(f)
    agora_dir = schema_path.parent if schema_path.parent.name != "v8" else schema_path.parent.parent
    chart_schema_path = agora_dir / "v2" / "chart_spec_v1.schema.json"
    with chart_schema_path.open() as f:
        chart_schema = json.load(f)
    import copy
    schema_copy = copy.deepcopy(schema)
    chart_defs = chart_schema.get("definitions", {})
    schema_copy.setdefault("definitions", {}).update(chart_defs)

    def _inline_refs(obj):
        if isinstance(obj, dict):
            res = {}
            for k, v in obj.items():
                if k == "$ref" and isinstance(v, str):
                    if v == "../v2/chart_spec_v1.schema.json":
                        # replace with inline chart_schema
                        res.update(_inline_refs(chart_schema))
                        continue
                    elif v.startswith("../v2/chart_spec_v1.schema.json#/definitions/"):
                        def_name = v.split("/")[-1]
                        res["$ref"] = f"#/definitions/{def_name}"
                        continue
                res[k] = _inline_refs(v)
            return res
        elif isinstance(obj, list):
            return [_inline_refs(x) for x in obj]
        return obj

    inlined_schema = _inline_refs(schema_copy)
    jsonschema.Draft7Validator(inlined_schema).validate(payload)


def _create_proposal_response(client: TestClient, body: dict | None = None):
    resp = client.post(
        "/bff/agora/strategies/strat-wb/trading-room/proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-proposal-{uuid.uuid4()}"},
        json=body or {"strategyVersion": "V4", "personalizationHints": {"density": "compact"}},
    )
    assert resp.status_code == 201, resp.text
    return resp


def _create_proposal(client: TestClient) -> dict:
    resp = _create_proposal_response(client)
    return resp.json()["data"]


def _accept_workspace(client: TestClient, proposal: dict) -> tuple[dict, str]:
    resp = client.post(
        f"/bff/agora/strategies/strat-wb/trading-room/proposals/{proposal['proposalId']}/accept",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-accept-{uuid.uuid4()}", "If-Match": '"tr-workspace:none"'},
        json={"expectedStatus": "preview"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["workspace"], resp.headers["etag"]


def test_workspace_proposal_returns_complete_v11_view_set_and_schema_valid():
    store = make_trading_room_store()
    client = _client(store)
    proposal = _create_proposal(client)

    assert proposal["strategyId"] == "strat-wb"
    assert proposal["strategyVersion"] == "V4"
    assert proposal["status"] == "preview"
    assert [view["id"] for view in proposal["views"]] == [
        "strategy_overview",
        "candidates_entry",
        "winner_branch_intelligence",
        "related_party_flow_migration",
        "event_lead",
        "positions_exit",
        "evidence_monitoring",
    ]
    assert proposal["rationale"]
    assert proposal["dataAvailability"]["status"] == "partial"
    assert proposal["warnings"]
    assert proposal["personalizationApplied"]["status"] == "applied"
    assert all(view["widgetCount"] == len(view["widgets"]) for view in proposal["views"])
    assert all(widget["widgetType"] and widget["chartSpec"]["kind"] for view in proposal["views"] for widget in view["widgets"])
    _workspace_schema_validate(proposal)
    print("✅ workspace proposal: complete V11 view set and schema-valid payload")


def test_workspace_proposal_preserves_generator_metadata_on_create_and_get():
    store = make_trading_room_store()
    client = _client(store)
    resp = _create_proposal_response(
        client,
        {
            "strategyVersion": "V4",
            "tradingRoomReady": True,
            "evidenceRefs": ["ev-wb-v4-001"],
            "dataFreshness": {
                "agora.candidate.members": {
                    "status": "complete",
                    "dataCutoff": "2026-06-28T23:00:00Z",
                }
            },
            "personalizationHints": {
                "density": "compact",
                "javascript": "alert(1)",
            },
        },
    )
    body = resp.json()
    proposal = body["data"]
    generator = body["meta"]["generator"]

    assert generator["status"] == "completed"
    assert generator["evidenceRefs"] == ["ev-wb-v4-001"]
    # agora.candidate.members is one of the nine known-unwired source
    # families -- the BFF has no local query path for it, so the caller's
    # claimed status/dataCutoff must not survive into the resolved freshness.
    assert generator["dataFreshness"]["agora.candidate.members"]["wired"] is False
    assert "dataCutoff" not in generator["dataFreshness"]["agora.candidate.members"]
    assert proposal["personalizationApplied"]["items"] == [{"key": "density", "value": "compact"}]
    assert any("Unsafe personalization hints ignored" in warning for warning in proposal["warnings"])
    candidate_source = next(
        source for source in proposal["dataAvailability"]["sources"]
        if source["dataSource"] == "agora.candidate.members"
    )
    assert candidate_source["status"] == "missing"
    assert "ev-wb-v4-001" in candidate_source["reason"]

    get_resp = client.get(
        f"/bff/agora/strategies/strat-wb/trading-room/proposals/{proposal['proposalId']}",
        headers={"Authorization": "Bearer test"},
    )
    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.json()["meta"]["generator"]["evidenceRefs"] == ["ev-wb-v4-001"]
    print("✅ workspace proposal generator metadata: create/get preserve evidence and freshness")


def test_workspace_proposal_derives_widget_availability_from_scoped_sources():
    store = make_trading_room_store()
    store.upsert_decision_event(_make_event(event_id="evt-wb", strategy_id="strat-wb"))
    client = _client(store)
    proposal = _create_proposal_response(
        client,
        {
            "strategyVersion": "V4",
            "evidenceRefs": ["ev-wb-001"],
        },
    ).json()["data"]

    widgets = {widget["id"]: widget for view in proposal["views"] for widget in view["widgets"]}
    # agora.trading.events is real BFF-owned truth: strat-wb has a real decision event.
    assert widgets["overview_decision_queue"]["dataAvailability"] == "full"
    # No workshop_store is wired in this client and none of the nine
    # unverified source families have a local query path, so both must be
    # honestly missing rather than defaulting to "partial".
    assert widgets["overview_candidate_funnel"]["dataAvailability"] == "missing"
    assert widgets["positions_pyramid_plan"]["dataAvailability"] == "missing"
    _workspace_schema_validate(proposal)


def test_workspace_proposal_forces_missing_for_unverified_known_sources_regardless_of_caller_claim():
    """AG-UIPOL-003 review round-4 item 1: none of the nine known source
    families the BFF has no local query path for can be forced to
    full/partial by caller-supplied dataFreshness -- every one of them
    always resolves to missing, regardless of what the caller claims."""
    store = make_trading_room_store()
    client = _client(store)
    resp = client.post(
        "/bff/agora/strategies/strat-forge-001/trading-room/proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-proposal-{uuid.uuid4()}"},
        json={
            "strategyVersion": "V4",
            "dataFreshness": {
                "agora.candidate.members": {"status": "full", "wired": True, "rowCount": 999},
                "winner_branch.score_breakdown": {"status": "full", "wired": True, "rowCount": 999},
                "winner_branch.branch_flow_daily": {"status": "full", "wired": True, "rowCount": 999},
                "winner_branch.branch_profitability": {"status": "full", "wired": True, "rowCount": 999},
                "winner_branch.identity_probability": {"status": "full", "wired": True, "rowCount": 999},
                "winner_branch.related_branch_flow": {"status": "full", "wired": True, "rowCount": 999},
                "winner_branch.event_lead": {"status": "full", "wired": True, "rowCount": 999},
                "agora.positions.summary": {"status": "full", "wired": True, "rowCount": 999},
                "agora.shadow.outcomes": {"status": "full", "wired": True, "rowCount": 999},
            },
        },
    )
    assert resp.status_code == 201, resp.text
    generator = resp.json()["meta"]["generator"]
    unverified_sources = {
        "agora.candidate.members",
        "winner_branch.score_breakdown",
        "winner_branch.branch_flow_daily",
        "winner_branch.branch_profitability",
        "winner_branch.identity_probability",
        "winner_branch.related_branch_flow",
        "winner_branch.event_lead",
        "agora.positions.summary",
        "agora.shadow.outcomes",
    }
    for source in unverified_sources:
        assert generator["dataFreshness"][source]["wired"] is False, source
        assert generator["dataFreshness"][source]["rowCount"] == 0, source

    proposal = resp.json()["data"]
    for view in proposal["views"]:
        for widget in view["widgets"]:
            if widget["dataSource"] in unverified_sources:
                assert widget["dataAvailability"] == "missing", widget["id"]
    print("✅ workspace proposal: caller-forged dataFreshness for unverified known sources is always ignored")


def test_workspace_proposal_no_workshop_store_reports_strategy_and_evidence_missing():
    """AG-UIPOL-003 review round-4 item 1: when no workshop_store is wired at
    all, `agora.strategy.summary` and `agora.research.evidence_refs` must not
    report full purely because the caller POSTed a normal request with
    claimed evidenceRefs -- there is no local signal to verify either
    against, so a plain POST must not return either as full."""
    store = make_trading_room_store()
    client = _client(store)  # no workshop_store wired
    resp = client.post(
        "/bff/agora/strategies/strat-no-store-001/trading-room/proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-proposal-{uuid.uuid4()}"},
        json={"strategyVersion": "V4", "evidenceRefs": ["ev-claimed-001", "ev-claimed-002"]},
    )
    assert resp.status_code == 201, resp.text
    generator = resp.json()["meta"]["generator"]
    assert generator["dataFreshness"]["agora.strategy.summary"]["wired"] is False
    assert generator["dataFreshness"]["agora.strategy.summary"]["rowCount"] == 0
    assert generator["dataFreshness"]["agora.research.evidence_refs"]["wired"] is False
    assert generator["dataFreshness"]["agora.research.evidence_refs"]["rowCount"] == 0

    proposal = resp.json()["data"]
    for source in ("agora.strategy.summary", "agora.research.evidence_refs"):
        widget = next(
            widget
            for view in proposal["views"]
            for widget in view["widgets"]
            if widget["dataSource"] == source
        )
        assert widget["dataAvailability"] != "full", source
    print("✅ workspace proposal: no workshop_store wired never reports full from a plain POST")


def test_workspace_proposal_strategy_summary_finds_ready_session_behind_non_ready_one():
    """AG-UIPOL-003 review round-4 item 2: an older non-ready workshop
    session for this strategy_id must not hide a newer ready session for the
    same strategy_id. The previous implementation stopped at the first
    matching session found and never checked any later match."""
    workshop_store = MemoryWorkshopStore()
    workshop_store.create_session({
        "workshop_id": "ws-old-not-ready-001",
        "tenant_id": "tenant-001",
        "user_id": "user-001",
        "strategy_id": "strat-dup-001",
        "status": "open",
        "created_at": _seq_timestamp(0),
    })
    workshop_store.create_session({
        "workshop_id": "ws-new-ready-001",
        "tenant_id": "tenant-001",
        "user_id": "user-001",
        "strategy_id": "strat-dup-001",
        "active_strategy_spec_registry_id": "strat-dup-001",
        "selected_version_id": "wv-new-ready-001",
        "status": "open",
        "created_at": _seq_timestamp(100),
    })
    workshop_store.create_readiness_assessment({
        "assessment_id": "ready-ws-new-ready-001",
        "workshop_id": "ws-new-ready-001",
        "strategy_id": "strat-dup-001",
        "workshop_version_id": "wv-new-ready-001",
        "strategy_spec_registry_id": "strat-dup-001",
        "assessment_version": 1,
        "highest_ready_gate": "trading_room",
        "gates": [
            {"gate": "preliminary_research", "state": "ready", "requirements": []},
            {"gate": "full_validation", "state": "ready", "requirements": []},
            {"gate": "trading_room", "state": "ready", "requirements": []},
        ],
        "evidence_refs": [
            {"ref_type": "evidence_bundle", "ref_id": "ev-ws-new-ready-001", "summary": "Newer ready proof"},
        ],
        "assessed_at": "2026-06-22T09:59:00Z",
    })

    store = make_trading_room_store()
    client = _client(store, workshop_store=workshop_store)
    resp = client.post(
        "/bff/agora/strategies/strat-dup-001/trading-room/proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-proposal-{uuid.uuid4()}"},
        json={"strategyVersion": "V4", "evidenceRefs": ["ev-ws-new-ready-001"]},
    )
    assert resp.status_code == 201, resp.text
    generator = resp.json()["meta"]["generator"]
    assert generator["dataFreshness"]["agora.strategy.summary"]["rowCount"] == 1
    assert generator["dataFreshness"]["agora.research.evidence_refs"]["rowCount"] == 1
    print("✅ workspace proposal: a newer ready session is found even when an older non-ready session for the same strategy_id sorts first")


def test_workspace_proposal_ignores_caller_forged_bff_derived_freshness():
    """A caller cannot claim `full` for a source the BFF itself verifies.

    Regression for AG-UIPOL-003 review: `agora.strategy.summary`,
    `agora.trading.events`, and `agora.research.evidence_refs` are computed
    from the real TradingRoomStore/workshop_store, so caller-supplied
    dataFreshness for these keys must be overridden, not honored via
    setdefault.
    """
    store = make_trading_room_store()
    workshop_store = _ready_workshop_store()  # only knows strat-ready-001
    client = _client(store, workshop_store=workshop_store)

    resp = client.post(
        "/bff/agora/strategies/strat-conflicting-001/trading-room/proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-proposal-{uuid.uuid4()}"},
        json={
            "strategyVersion": "V4",
            "dataFreshness": {
                "agora.strategy.summary": {"status": "full", "rowCount": 999, "wired": True},
                "agora.trading.events": {"status": "full", "rowCount": 999, "wired": True},
                "agora.research.evidence_refs": {"status": "full", "rowCount": 999, "wired": True},
            },
        },
    )
    assert resp.status_code == 201, resp.text
    proposal = resp.json()["data"]
    generator = resp.json()["meta"]["generator"]

    # BFF truth: strat-conflicting-001 has no matching workshop session, no
    # decision events, and no evidence refs -- the caller's forged "full"
    # claims must not survive into the resolved dataFreshness.
    assert generator["dataFreshness"]["agora.strategy.summary"]["rowCount"] == 0
    assert generator["dataFreshness"]["agora.trading.events"]["rowCount"] == 0
    assert generator["dataFreshness"]["agora.research.evidence_refs"]["rowCount"] == 0

    strategy_summary_widget = next(
        widget
        for view in proposal["views"]
        for widget in view["widgets"]
        if widget["dataSource"] == "agora.strategy.summary"
    )
    assert strategy_summary_widget["dataAvailability"] != "full"
    print("✅ workspace proposal: caller-forged BFF-derived dataFreshness is overridden by real store truth")


def test_workspace_proposal_derives_full_from_real_scoped_workshop_session():
    """A real ready StrategySpec version for the caller's own scope reports full.

    Regression for AG-UIPOL-003 review: `_workspace_data_freshness` previously
    called `workshop_store.list_sessions(limit=100)` without the required
    `user_id`/`tenant_id` keyword arguments; MemoryWorkshopStore.list_sessions
    requires them, so the call raised and was silently swallowed, making a
    genuinely ready strategy report as not-full. Passing the caller's real
    scope must let a real matching session resolve to full.
    """
    store = make_trading_room_store()
    workshop_store = _ready_workshop_store(
        user_id="user-001",
        tenant_id="tenant-001",
        strategy_id="strat-ready-001",
    )
    client = _client(store, user_id="user-001", tenant_id="tenant-001", workshop_store=workshop_store)

    resp = client.post(
        "/bff/agora/strategies/strat-ready-001/trading-room/proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-proposal-{uuid.uuid4()}"},
        json={"strategyVersion": "V4"},
    )
    assert resp.status_code == 201, resp.text
    generator = resp.json()["meta"]["generator"]
    assert generator["dataFreshness"]["agora.strategy.summary"]["rowCount"] == 1

    proposal = resp.json()["data"]
    strategy_summary_widget = next(
        widget
        for view in proposal["views"]
        for widget in view["widgets"]
        if widget["dataSource"] == "agora.strategy.summary"
    )
    assert strategy_summary_widget["dataAvailability"] == "full"
    print("✅ workspace proposal: real scoped workshop session for the caller's own tenant/user reports full")


def test_workspace_proposal_forged_evidence_refs_are_ignored():
    """AG-UIPOL-003 review round-3 item 1: a caller cannot forge `full`
    availability by supplying evidenceRefs that don't correspond to any real
    evidence ref in the scoped ready readiness assessment. Only evidence refs
    that match a real `ref_id` on the ready session's assessment count."""
    store = make_trading_room_store()
    workshop_store = _ready_workshop_store()  # real evidence ref_id is ev-ws-ready-001
    client = _client(store, workshop_store=workshop_store)

    forged = client.post(
        "/bff/agora/strategies/strat-ready-001/trading-room/proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-proposal-{uuid.uuid4()}"},
        json={"strategyVersion": "V4", "evidenceRefs": ["totally-forged-ref-001", "another-forged-ref"]},
    )
    assert forged.status_code == 201, forged.text
    forged_generator = forged.json()["meta"]["generator"]
    assert forged_generator["dataFreshness"]["agora.research.evidence_refs"]["rowCount"] == 0

    forged_proposal = forged.json()["data"]
    evidence_widget = next(
        widget
        for view in forged_proposal["views"]
        for widget in view["widgets"]
        if widget["dataSource"] == "agora.research.evidence_refs"
    )
    assert evidence_widget["dataAvailability"] != "full"

    genuine = client.post(
        "/bff/agora/strategies/strat-ready-001/trading-room/proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-proposal-{uuid.uuid4()}"},
        json={"strategyVersion": "V4", "evidenceRefs": ["ev-ws-ready-001", "totally-forged-ref-001"]},
    )
    assert genuine.status_code == 201, genuine.text
    assert genuine.json()["meta"]["generator"]["dataFreshness"]["agora.research.evidence_refs"]["rowCount"] == 1
    print("✅ workspace proposal: forged evidenceRefs are ignored; only real scoped evidence refs count")


def test_workspace_proposal_non_ready_session_does_not_report_full_strategy_summary():
    """AG-UIPOL-003 review round-3 item 1: a workshop session that exists for
    the requested strategy_id but has not reached the trading_room readiness
    gate must not report `agora.strategy.summary` as full. Existence alone is
    not readiness."""
    workshop_store = MemoryWorkshopStore()
    workshop_store.create_session({
        "workshop_id": "ws-not-ready-001",
        "tenant_id": "tenant-001",
        "user_id": "user-001",
        "strategy_id": "strat-not-ready-001",
        "status": "open",
    })

    store = make_trading_room_store()
    client = _client(store, workshop_store=workshop_store)
    resp = client.post(
        "/bff/agora/strategies/strat-not-ready-001/trading-room/proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-proposal-{uuid.uuid4()}"},
        json={"strategyVersion": "V4"},
    )
    assert resp.status_code == 201, resp.text
    generator = resp.json()["meta"]["generator"]
    assert generator["dataFreshness"]["agora.strategy.summary"]["rowCount"] == 0

    proposal = resp.json()["data"]
    strategy_summary_widget = next(
        widget
        for view in proposal["views"]
        for widget in view["widgets"]
        if widget["dataSource"] == "agora.strategy.summary"
    )
    assert strategy_summary_widget["dataAvailability"] != "full"
    print("✅ workspace proposal: an existing-but-not-ready workshop session does not report full")


def test_workspace_proposal_strategy_summary_paginates_across_all_sessions():
    """AG-UIPOL-003 review round-3 item 1: a real ready session for the
    requested strategy_id must be found even when it is not on the first
    list_sessions() page.

    Regression: `_workspace_data_freshness` previously called
    `workshop_store.list_sessions(limit=100)` once and discarded
    `next_cursor`, silently missing a real ready session beyond the first
    page of an operator's sessions.
    """
    workshop_store = MemoryWorkshopStore()
    for i in range(120):
        workshop_store.create_session({
            "workshop_id": f"ws-filler-{i:03d}",
            "tenant_id": "tenant-001",
            "user_id": "user-001",
            "strategy_id": f"strat-filler-{i:03d}",
            "status": "open",
            "created_at": _seq_timestamp(i),
        })
    workshop_store.create_session({
        "workshop_id": "ws-paged-ready-001",
        "tenant_id": "tenant-001",
        "user_id": "user-001",
        "strategy_id": "strat-paged-ready-001",
        "active_strategy_spec_registry_id": "strat-paged-ready-001",
        "selected_version_id": "wv-paged-ready-001",
        "status": "open",
        "created_at": _seq_timestamp(500),
    })
    workshop_store.create_readiness_assessment({
        "assessment_id": "ready-ws-paged-ready-001",
        "workshop_id": "ws-paged-ready-001",
        "strategy_id": "strat-paged-ready-001",
        "workshop_version_id": "wv-paged-ready-001",
        "strategy_spec_registry_id": "strat-paged-ready-001",
        "assessment_version": 1,
        "highest_ready_gate": "trading_room",
        "gates": [
            {"gate": "preliminary_research", "state": "ready", "requirements": []},
            {"gate": "full_validation", "state": "ready", "requirements": []},
            {"gate": "trading_room", "state": "ready", "requirements": []},
        ],
        "evidence_refs": [
            {"ref_type": "evidence_bundle", "ref_id": "ev-ws-paged-ready-001", "summary": "Paged ready proof"},
        ],
        "assessed_at": "2026-06-22T09:59:00Z",
    })

    store = make_trading_room_store()
    client = _client(store, workshop_store=workshop_store)
    resp = client.post(
        "/bff/agora/strategies/strat-paged-ready-001/trading-room/proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-proposal-{uuid.uuid4()}"},
        json={"strategyVersion": "V4", "evidenceRefs": ["ev-ws-paged-ready-001"]},
    )
    assert resp.status_code == 201, resp.text
    generator = resp.json()["meta"]["generator"]
    assert generator["dataFreshness"]["agora.strategy.summary"]["rowCount"] == 1
    assert generator["dataFreshness"]["agora.research.evidence_refs"]["rowCount"] == 1
    print("✅ workspace proposal: strategy-summary/evidence-refs lookup paginates past the first list_sessions page")


def test_workspace_proposal_get_and_accept_materializes_active_workspace():
    store = make_trading_room_store()
    client = _client(store)
    proposal = _create_proposal(client)

    get_resp = client.get(
        f"/bff/agora/strategies/strat-wb/trading-room/proposals/{proposal['proposalId']}",
        headers={"Authorization": "Bearer test"},
    )
    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.headers["etag"].startswith('"tr-proposal:')
    assert get_resp.json()["data"]["proposalId"] == proposal["proposalId"]

    workspace, etag = _accept_workspace(client, proposal)
    assert workspace["status"] == "active"
    assert workspace["generatedBy"] == "trading_servant"
    assert workspace["dashboardVersion"] == 1
    assert workspace["activeViewId"] == "strategy_overview"
    assert len(workspace["views"]) == 7
    assert etag.startswith('"tr-workspace:')
    _workspace_schema_validate(workspace)
    print("✅ workspace accept: preview proposal materializes active workspace")


def test_workspace_layout_requires_etag_and_supports_remove_restore():
    store = make_trading_room_store()
    client = _client(store)
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    workspace_id = workspace["id"]
    widget_id = "overview_candidate_funnel"

    missing = client.patch(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/layout",
        headers={"Authorization": "Bearer test"},
        json={"operations": [{"kind": "move_widget", "widgetId": widget_id, "payload": {"x": 1}}]},
    )
    assert missing.status_code == 428, missing.text

    moved = client.patch(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/layout",
        headers={"Authorization": "Bearer test", "If-Match": etag, "Idempotency-Key": "idem-layout-move"},
        json={"operations": [{"kind": "move_widget", "widgetId": widget_id, "payload": {"x": 1, "y": 1}}]},
    )
    assert moved.status_code == 200, moved.text
    moved_workspace = moved.json()["data"]
    assert moved_workspace["dashboardVersion"] == 2
    moved_widget = next(w for v in moved_workspace["views"] for w in v["widgets"] if w["id"] == widget_id)
    assert moved_widget["placement"]["x"] == 1
    assert moved_widget["placement"]["y"] == 1

    stale = client.patch(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/layout",
        headers={"Authorization": "Bearer test", "If-Match": etag, "Idempotency-Key": "idem-layout-stale"},
        json={"operations": [{"kind": "resize_widget", "widgetId": widget_id, "payload": {"width": 5}}]},
    )
    assert stale.status_code == 412, stale.text

    remove = client.patch(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/layout",
        headers={"Authorization": "Bearer test", "If-Match": moved.headers["etag"], "Idempotency-Key": "idem-layout-remove"},
        json={"operations": [{"kind": "remove_widget", "widgetId": widget_id, "payload": {}}]},
    )
    assert remove.status_code == 200, remove.text
    removed_widget = next(w for v in remove.json()["data"]["views"] for w in v["widgets"] if w["id"] == widget_id)
    assert removed_widget["visible"] is False

    restore = client.patch(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/layout",
        headers={"Authorization": "Bearer test", "If-Match": remove.headers["etag"], "Idempotency-Key": "idem-layout-restore"},
        json={"operations": [{"kind": "add_registered_widget", "payload": {"widgetId": widget_id}}]},
    )
    assert restore.status_code == 200, restore.text
    restored_widget = next(w for v in restore.json()["data"]["views"] for w in v["widgets"] if w["id"] == widget_id)
    assert restored_widget["visible"] is True

    added_widget_spec = dict(restored_widget)
    added_widget_spec["id"] = "overview_candidate_funnel_layout_copy"
    added_widget_spec["title"] = "Candidate Funnel copy"
    add_widget = client.patch(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/layout",
        headers={"Authorization": "Bearer test", "If-Match": restore.headers["etag"], "Idempotency-Key": "idem-layout-add-widget"},
        json={"operations": [{"kind": "add_registered_widget", "payload": {"viewId": "strategy_overview", "widgetSpec": added_widget_spec}}]},
    )
    assert add_widget.status_code == 200, add_widget.text
    overview = next(v for v in add_widget.json()["data"]["views"] if v["id"] == "strategy_overview")
    assert overview["widgetCount"] == len(overview["widgets"])
    assert any(w["id"] == "overview_candidate_funnel_layout_copy" for w in overview["widgets"])
    print("✅ workspace layout: ETag, stale-write, remove, and restore semantics")


def test_workspace_layout_add_registered_widget_requires_data_availability():
    """AG-UIPOL-003 review round-3 item 2: the add_registered_widget layout
    op must reject a widgetSpec with missing dataAvailability and normalize
    legacy complete/unavailable values, instead of silently persisting
    whatever the caller sent.

    Regression: `_apply_workspace_layout_ops` previously appended the new
    widget to the view without validating dataAvailability at all on this
    path (HTTP 200 for a widget with no dataAvailability field).
    """
    store = make_trading_room_store()
    client = _client(store)
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    workspace_id = workspace["id"]
    view_id = workspace["views"][0]["id"]

    widget_no_availability = dict(workspace["views"][0]["widgets"][0])
    widget_no_availability["id"] = "custom_layout_no_availability"
    del widget_no_availability["dataAvailability"]
    missing_resp = client.patch(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/layout",
        headers={"Authorization": "Bearer test", "If-Match": etag, "Idempotency-Key": "idem-layout-add-no-avail"},
        json={
            "operations": [
                {
                    "kind": "add_registered_widget",
                    "payload": {"viewId": view_id, "widgetSpec": widget_no_availability},
                }
            ]
        },
    )
    assert missing_resp.status_code == 422, missing_resp.text
    assert "dataAvailability" in missing_resp.text

    widget_legacy = dict(workspace["views"][0]["widgets"][0])
    widget_legacy["id"] = "custom_layout_legacy_availability"
    widget_legacy["dataAvailability"] = "unavailable"
    legacy_resp = client.patch(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/layout",
        headers={"Authorization": "Bearer test", "If-Match": etag, "Idempotency-Key": "idem-layout-add-legacy-avail"},
        json={
            "operations": [
                {
                    "kind": "add_registered_widget",
                    "payload": {"viewId": view_id, "widgetSpec": widget_legacy},
                }
            ]
        },
    )
    assert legacy_resp.status_code == 200, legacy_resp.text
    added = next(
        w
        for v in legacy_resp.json()["data"]["views"]
        for w in v["widgets"]
        if w["id"] == "custom_layout_legacy_availability"
    )
    assert added["dataAvailability"] == "missing"
    print("✅ workspace layout add_registered_widget: dataAvailability required and legacy values normalized")


def test_workspace_view_and_widget_mutations_are_registry_validated():
    store = make_trading_room_store()
    client = _client(store)
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    workspace_id = workspace["id"]
    view = dict(workspace["views"][0])
    view["id"] = "custom_evidence"
    view["title"] = "Custom Evidence"
    view["order"] = 8
    view["widgets"] = []
    view["widgetCount"] = 0

    add_view = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/views",
        headers={"Authorization": "Bearer test", "If-Match": etag, "Idempotency-Key": "idem-add-view"},
        json={"viewSpec": view},
    )
    assert add_view.status_code == 201, add_view.text

    widget = dict(workspace["views"][0]["widgets"][0])
    widget["id"] = "custom_candidate_funnel"
    add_widget = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets",
        headers={"Authorization": "Bearer test", "If-Match": add_view.headers["etag"], "Idempotency-Key": "idem-add-widget"},
        json={"viewId": "custom_evidence", "widgetSpec": widget},
    )
    assert add_widget.status_code == 201, add_widget.text
    custom_view = next(v for v in add_widget.json()["data"]["views"] if v["id"] == "custom_evidence")
    assert custom_view["widgetCount"] == 1

    bad_widget = dict(widget)
    bad_widget["id"] = "bad_widget"
    bad_widget["widgetType"] = "not_allowlisted"
    bad = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets",
        headers={"Authorization": "Bearer test", "If-Match": add_widget.headers["etag"], "Idempotency-Key": "idem-add-widget-bad"},
        json={"viewId": "custom_evidence", "widgetSpec": bad_widget},
    )
    assert bad.status_code == 422, bad.text
    assert "not found in widget_registry.v2" in bad.text
    print("✅ workspace view/widget mutation: add routes and registry validation")


def test_workspace_widget_mutation_requires_and_normalizes_data_availability():
    """AG-UIPOL-003 review item 2: per-widget dataAvailability must be present
    and valid on operator-submitted widget mutations, with legacy
    complete/unavailable values normalized to full/missing."""
    store = make_trading_room_store()
    client = _client(store)
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    workspace_id = workspace["id"]

    widget_missing = dict(workspace["views"][0]["widgets"][0])
    widget_missing["id"] = "custom_missing_availability"
    del widget_missing["dataAvailability"]
    missing_resp = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets",
        headers={"Authorization": "Bearer test", "If-Match": etag, "Idempotency-Key": "idem-add-widget-no-avail"},
        json={"viewId": workspace["views"][0]["id"], "widgetSpec": widget_missing},
    )
    assert missing_resp.status_code == 422, missing_resp.text
    assert "dataAvailability" in missing_resp.text

    widget_legacy = dict(workspace["views"][0]["widgets"][0])
    widget_legacy["id"] = "custom_legacy_availability"
    widget_legacy["dataAvailability"] = "unavailable"
    legacy_resp = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets",
        headers={"Authorization": "Bearer test", "If-Match": etag, "Idempotency-Key": "idem-add-widget-legacy-avail"},
        json={"viewId": workspace["views"][0]["id"], "widgetSpec": widget_legacy},
    )
    assert legacy_resp.status_code == 201, legacy_resp.text
    added = next(
        w for v in legacy_resp.json()["data"]["views"] for w in v["widgets"] if w["id"] == "custom_legacy_availability"
    )
    assert added["dataAvailability"] == "missing"

    patch_resp = client.patch(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets/custom_legacy_availability",
        headers={
            "Authorization": "Bearer test",
            "If-Match": legacy_resp.headers["etag"],
            "Idempotency-Key": "idem-patch-widget-legacy-avail",
        },
        json={"patch": {"dataAvailability": "complete"}},
    )
    assert patch_resp.status_code == 200, patch_resp.text
    patched = next(
        w for v in patch_resp.json()["data"]["views"] for w in v["widgets"] if w["id"] == "custom_legacy_availability"
    )
    assert patched["dataAvailability"] == "full"
    print("✅ workspace widget mutation: dataAvailability required and legacy values normalized")


def test_workspace_load_normalizes_legacy_availability_for_unrelated_mutations():
    """AG-UIPOL-003 review round-3 item 3: a persisted pre-rename
    complete/unavailable dataAvailability value on one widget must not 422 a
    PATCH on a different, unrelated widget in the same workspace.

    Regression: `_load_workspace_for_identity` previously returned the raw
    stored record; a literal legacy value surviving into
    `_validate_widget`'s full-widget revalidation on an unrelated PATCH
    failed the current full/partial/missing enum check.
    """
    store = make_trading_room_store()
    client = _client(store)
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    workspace_id = workspace["id"]

    legacy_widget_id = "overview_candidate_funnel"
    other_widget_id = "overview_strategy_health"

    raw = json.loads(json.dumps(workspace))
    for widget in raw["views"][0]["widgets"]:
        if widget["id"] == legacy_widget_id:
            widget["dataAvailability"] = "complete"
    store.upsert_workspace(raw, tenant_id="tenant-001", user_id="user-001")

    fresh = client.get(
        f"/bff/agora/trading-room/workspaces/{workspace_id}",
        headers={"Authorization": "Bearer test"},
    )
    assert fresh.status_code == 200, fresh.text
    legacy_widget = next(
        w for v in fresh.json()["data"]["views"] for w in v["widgets"] if w["id"] == legacy_widget_id
    )
    assert legacy_widget["dataAvailability"] == "full"

    patch = client.patch(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets/{other_widget_id}",
        headers={
            "Authorization": "Bearer test",
            "If-Match": fresh.headers["etag"],
            "Idempotency-Key": "idem-unrelated-legacy-patch",
        },
        json={"patch": {"title": "Renamed unrelated widget"}},
    )
    assert patch.status_code == 200, patch.text
    patched_other = next(
        w for v in patch.json()["data"]["views"] for w in v["widgets"] if w["id"] == other_widget_id
    )
    assert patched_other["title"] == "Renamed unrelated widget"
    print("✅ workspace load: legacy dataAvailability normalizes so an unrelated widget PATCH does not 422")


def test_workspace_rejects_servant_direct_patch_and_code_injection():
    store = make_trading_room_store()
    client = _client(store)
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    workspace_id = workspace["id"]
    widget = workspace["views"][0]["widgets"][0]
    widget_id = widget["id"]

    servant = client.patch(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets/{widget_id}",
        headers={"Authorization": "Bearer test", "If-Match": etag, "Idempotency-Key": "idem-servant-direct"},
        json={"initiatedBy": "trading_servant", "title": "Servant direct mutation"},
    )
    assert servant.status_code == 409, servant.text
    assert servant.json()["detail"]["reason"] == "servant_direct_widget_patch_not_allowed"

    fresh = client.get(
        f"/bff/agora/trading-room/workspaces/{workspace_id}",
        headers={"Authorization": "Bearer test"},
    )
    bad_chart = dict(widget["chartSpec"])
    bad_chart["options"] = {"formatter": "<script>alert(1)</script>"}
    injected = client.patch(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets/{widget_id}",
        headers={"Authorization": "Bearer test", "If-Match": fresh.headers["etag"], "Idempotency-Key": "idem-code-injection"},
        json={"chartSpec": bad_chart},
    )
    assert injected.status_code == 422, injected.text
    assert "Forbidden content pattern" in injected.text
    print("✅ workspace widget patch: servant direct mutation and code injection rejected")


def test_workspace_cross_user_read_is_forbidden():
    store = make_trading_room_store()
    owner_client = _client(store, user_id="owner-user", tenant_id="tenant-001")
    other_client = _client(store, user_id="other-user", tenant_id="tenant-001")
    workspace, _etag = _accept_workspace(owner_client, _create_proposal(owner_client))

    resp = other_client.get(
        f"/bff/agora/trading-room/workspaces/{workspace['id']}",
        headers={"Authorization": "Bearer test"},
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["reason"] == "cross_user_workspace_access_forbidden"
    print("✅ workspace scope: cross-user reads are forbidden")


def _make_revised_widget(widget: dict, *, title_suffix: str = "Revised") -> dict:
    proposed = json.loads(json.dumps(widget))
    proposed["title"] = f"{widget['title']} {title_suffix}"
    proposed["purpose"] = f"{widget['purpose']} Revised for faster comparison."
    proposed["whyIncluded"] = f"{widget['whyIncluded']} Revision keeps the same allowlisted data source."
    proposed["chartSpec"] = {
        **proposed["chartSpec"],
        "kind": "bar",
        "encodings": {
            "x": {"field": "label", "type": "nominal"},
            "y": {"field": "value", "type": "quantitative"},
        },
    }
    return proposed


def test_widget_revision_proposal_apply_preserves_before_after_and_records_version():
    store = make_trading_room_store()
    client = _client(store)
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    workspace_id = workspace["id"]
    widget = next(w for v in workspace["views"] for w in v["widgets"] if w["id"] == "overview_candidate_funnel")
    proposed = _make_revised_widget(widget, title_suffix="Bar")

    create = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets/{widget['id']}/revision-proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": "idem-widget-revision-create"},
        json={
            "instruction": "改成長條圖，方便快速比較候選狀態。",
            "proposedSpec": proposed,
            "rationale": "目前漏斗適合流程探索，長條圖較適合快速比較各狀態數量。",
            "warnings": ["兩個候選狀態仍為推定資料。"],
            "dataAvailability": "partial",
        },
    )
    assert create.status_code == 201, create.text
    proposal = create.json()["data"]
    assert proposal["status"] == "preview"
    assert proposal["beforeSpec"] == widget
    assert proposal["proposedSpec"]["title"].endswith("Bar")
    assert proposal["rationale"]
    assert proposal["warnings"]
    assert proposal["dataAvailability"] == "partial"
    _workspace_schema_validate(proposal)

    accept = client.post(
        f"/bff/agora/trading-room/widget-revision-proposals/{proposal['id']}/accept",
        headers={"Authorization": "Bearer test", "If-Match": etag, "Idempotency-Key": "idem-widget-revision-accept"},
        json={"acceptanceAction": "apply"},
    )
    assert accept.status_code == 200, accept.text
    data = accept.json()["data"]
    assert data["proposal"]["status"] == "accepted"
    assert data["proposal"]["beforeSpec"] == widget
    assert data["proposal"]["proposedSpec"] == proposed
    assert data["workspace"]["dashboardVersion"] == 2
    applied = next(w for v in data["workspace"]["views"] for w in v["widgets"] if w["id"] == widget["id"])
    assert applied["title"].endswith("Bar")
    assert data["version"]["changeLog"]["sourceRevisionProposalId"] == proposal["id"]
    assert data["version"]["changeLog"]["affectedWidgets"] == [widget["id"]]
    _workspace_schema_validate(data["version"])

    versions = client.get(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/versions",
        headers={"Authorization": "Bearer test"},
    )
    assert versions.status_code == 200, versions.text
    assert [v["dashboardVersion"] for v in versions.json()["data"]] == [1, 2]
    assert versions.json()["data"][1]["changeSummary"].startswith("accepted widget revision")
    print("✅ widget revision: apply preserves before/proposed specs and records change log")


def test_widget_revision_proposal_normalizes_legacy_complete_unavailable_values():
    """Legacy `complete`/`unavailable` dataAvailability values are mapped to
    the current `full`/`missing` vocabulary instead of failing validation.

    Regression for AG-UIPOL-003 review item 3: an out-of-date FE build (or a
    persisted pre-rename record) sending the old widget-revision vocabulary
    must not crash the Winner Branch route with a 422.
    """
    store = make_trading_room_store()
    client = _client(store)
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    workspace_id = workspace["id"]
    widget = next(w for v in workspace["views"] for w in v["widgets"] if w["id"] == "overview_candidate_funnel")
    proposed = _make_revised_widget(widget, title_suffix="Legacy")
    proposed["dataAvailability"] = "complete"

    create = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets/{widget['id']}/revision-proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": "idem-widget-revision-legacy"},
        json={
            "instruction": "Legacy vocabulary compatibility check.",
            "proposedSpec": proposed,
            "rationale": "Confirms complete/unavailable map to full/missing.",
            "warnings": [],
            "dataAvailability": "unavailable",
        },
    )
    assert create.status_code == 201, create.text
    proposal = create.json()["data"]
    assert proposal["dataAvailability"] == "missing"
    assert proposal["proposedSpec"]["dataAvailability"] == "full"
    print("✅ widget revision: legacy complete/unavailable values normalize to full/missing")


def test_widget_revision_accept_normalizes_legacy_availability_elsewhere_in_view():
    """AG-UIPOL-003 review round-3 item 3: a legacy complete/unavailable
    value persisted on a DIFFERENT widget in the same view must not 422 an
    otherwise-unrelated widget-revision-proposal accept.

    Regression: `accept_widget_revision_proposal` revalidates the whole
    updated view; a sibling widget's raw pre-rename literal value failed the
    full/partial/missing enum check even though the proposal never touched
    that widget.
    """
    store = make_trading_room_store()
    client = _client(store)
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    workspace_id = workspace["id"]
    widget = next(w for v in workspace["views"] for w in v["widgets"] if w["id"] == "overview_candidate_funnel")
    sibling_widget_id = "overview_strategy_health"

    proposed = _make_revised_widget(widget, title_suffix="Sibling-legacy-check")
    create = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets/{widget['id']}/revision-proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": "idem-revision-legacy-sibling-create"},
        json={
            "instruction": "Check sibling legacy availability does not block accept.",
            "proposedSpec": proposed,
            "rationale": "Confirms load-time normalization applies to the whole view.",
            "warnings": [],
            "dataAvailability": "partial",
        },
    )
    assert create.status_code == 201, create.text
    proposal = create.json()["data"]

    # Simulate a persisted pre-rename sibling widget in the same view.
    raw = json.loads(json.dumps(workspace))
    for view in raw["views"]:
        for w in view.get("widgets") or []:
            if w["id"] == sibling_widget_id:
                w["dataAvailability"] = "unavailable"
    store.upsert_workspace(raw, tenant_id="tenant-001", user_id="user-001")

    fresh = client.get(
        f"/bff/agora/trading-room/workspaces/{workspace_id}",
        headers={"Authorization": "Bearer test"},
    )
    assert fresh.status_code == 200, fresh.text

    accept = client.post(
        f"/bff/agora/trading-room/widget-revision-proposals/{proposal['id']}/accept",
        headers={
            "Authorization": "Bearer test",
            "If-Match": fresh.headers["etag"],
            "Idempotency-Key": "idem-revision-legacy-sibling-accept",
        },
        json={"acceptanceAction": "apply"},
    )
    assert accept.status_code == 200, accept.text
    sibling = next(
        w
        for v in accept.json()["data"]["workspace"]["views"]
        for w in v["widgets"]
        if w["id"] == sibling_widget_id
    )
    assert sibling["dataAvailability"] == "missing"
    print("✅ widget revision accept: legacy sibling widget dataAvailability normalizes instead of 422ing")


def test_widget_revision_keep_original_adds_copy_and_rollback_creates_new_version():
    store = make_trading_room_store()
    client = _client(store)
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    workspace_id = workspace["id"]
    widget = next(w for v in workspace["views"] for w in v["widgets"] if w["id"] == "overview_strategy_health")
    proposed = _make_revised_widget(widget, title_suffix="Copy")

    create = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets/{widget['id']}/revision-proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": "idem-widget-copy-create"},
        json={
            "instruction": "保留原圖，再新增長條圖版本。",
            "proposedSpec": proposed,
            "rationale": "原始 gauge 適合單點狀態，長條圖適合拆解健康度來源。",
            "warnings": [],
            "dataAvailability": "partial",
        },
    )
    assert create.status_code == 201, create.text
    proposal = create.json()["data"]

    keep_copy = client.post(
        f"/bff/agora/trading-room/widget-revision-proposals/{proposal['id']}/accept",
        headers={"Authorization": "Bearer test", "If-Match": etag, "Idempotency-Key": "idem-widget-copy-accept"},
        json={
            "acceptanceAction": "keep_original_add_modified_copy",
            "copyWidgetId": "overview_strategy_health_copy",
        },
    )
    assert keep_copy.status_code == 200, keep_copy.text
    copied_workspace = keep_copy.json()["data"]["workspace"]
    copied_widgets = [w for v in copied_workspace["views"] for w in v["widgets"]]
    assert any(w["id"] == widget["id"] and w["title"] == widget["title"] for w in copied_widgets)
    assert any(w["id"] == "overview_strategy_health_copy" and w["title"].endswith("Copy") for w in copied_widgets)
    assert keep_copy.json()["data"]["version"]["changeLog"]["affectedWidgets"] == [
        widget["id"],
        "overview_strategy_health_copy",
    ]

    versions = client.get(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/versions",
        headers={"Authorization": "Bearer test"},
    )
    assert versions.status_code == 200, versions.text
    first_version_id = versions.json()["data"][0]["id"]
    assert [v["dashboardVersion"] for v in versions.json()["data"]] == [1, 2]

    rollback = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/versions/{first_version_id}/rollback",
        headers={
            "Authorization": "Bearer test",
            "If-Match": keep_copy.headers["etag"],
            "Idempotency-Key": "idem-widget-copy-rollback",
        },
        json={"reason": "回到交易僕人的初始提案。"},
    )
    assert rollback.status_code == 200, rollback.text
    restored = rollback.json()["data"]["workspace"]
    assert restored["dashboardVersion"] == 3
    assert not any(w["id"] == "overview_strategy_health_copy" for v in restored["views"] for w in v["widgets"])
    assert rollback.json()["data"]["version"]["changeLog"]["rollbackOfVersionId"] == first_version_id
    _workspace_schema_validate(rollback.json()["data"]["version"])
    print("✅ widget revision: keep-original-copy and rollback are append-only versioned")


def test_workspace_widget_spec_22_round_trips_through_add_reload_and_rollback():
    from .test_library_entitlement import _widget22

    client = _client(make_trading_room_store())
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    workspace_id = workspace["id"]
    view_id = workspace["views"][0]["id"]
    headers = {"Authorization": "Bearer test"}
    widget = {**_widget22(), "id": "spec22_widget", "dataAvailability": "full"}

    added = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets",
        headers={**headers, "If-Match": etag, "Idempotency-Key": "idem-spec22-add"},
        json={"viewId": view_id, "widgetSpec": widget},
    )
    assert added.status_code == 201, added.text

    def saved(body):
        return next(w for v in body["views"] for w in v["widgets"] if w["id"] == "spec22_widget")

    def assert_preserved(body):
        got = saved(body)
        assert got["specVersion"] == "2.2" and got["spec_version"] == "2.2"
        assert got["registryVersion"] == widget["registryVersion"] and got["registryChecksum"] == widget["registryChecksum"]
        assert got["chartSpec"]["spec_version"] == "2.1" and got["query"] == widget["query"]
        assert got["dependency_pins"] == widget["dependency_pins"]

    assert_preserved(added.json()["data"])
    reloaded = client.get(f"/bff/agora/trading-room/workspaces/{workspace_id}", headers=headers)
    assert reloaded.status_code == 200, reloaded.text
    assert_preserved(reloaded.json()["data"])

    # a later append-only version (a legacy widget with no declared spec_version) and rollback to the 2.2 version
    legacy = next(w for v in workspace["views"] for w in v["widgets"])
    legacy_copy = {**copy.deepcopy(legacy), "id": "legacy_copy"}
    second = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets",
        headers={**headers, "If-Match": added.headers["etag"], "Idempotency-Key": "idem-spec22-legacy"},
        json={"viewId": view_id, "widgetSpec": legacy_copy},
    )
    assert second.status_code == 201, second.text
    assert "specVersion" not in saved_legacy(second.json()["data"], "legacy_copy")
    versions = client.get(f"/bff/agora/trading-room/workspaces/{workspace_id}/versions", headers=headers).json()["data"]
    with_spec22 = versions[-2]["id"]
    rollback = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/versions/{with_spec22}/rollback",
        headers={**headers, "If-Match": second.headers["etag"], "Idempotency-Key": "idem-spec22-rollback"},
        json={"reason": "restore WidgetSpec 2.2"},
    )
    assert rollback.status_code == 200, rollback.text
    assert_preserved(rollback.json()["data"]["workspace"])

    # refused: contradictory aliases and an unknown spec version never reach the store
    for override in ({"spec_version": "2.1"}, {"specVersion": "2.5", "spec_version": "2.5"}, {"id": "bad_a", "registryVersion": "latest", "registry_version": "latest"}):
        bad = client.post(
            f"/bff/agora/trading-room/workspaces/{workspace_id}/widgets",
            headers={**headers, "If-Match": rollback.headers["etag"], "Idempotency-Key": f"idem-bad-{len(override)}-{sorted(override)[0]}"},
            json={"viewId": view_id, "widgetSpec": {**widget, "id": override.get("id", "bad_widget"), **override}},
        )
        assert bad.status_code in (400, 422), (override, bad.text)


def saved_legacy(body, widget_id):
    return next(w for v in body["views"] for w in v["widgets"] if w["id"] == widget_id)


def test_workspace_version_rollback_normalizes_legacy_availability():
    """AG-UIPOL-003 review round-3 item 3: rolling back to a dashboard
    version recorded before the full/partial/missing rename must not 422 on
    the old complete/unavailable literal values that version stored.

    Regression: `rollback_workspace_version` restored a version's raw
    `views` straight from the store and revalidated them; a pre-rename
    literal value failed the current full/partial/missing enum check.
    """
    store = make_trading_room_store()
    client = _client(store)
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    workspace_id = workspace["id"]

    legacy_alias = {"full": "complete", "partial": "partial", "missing": "unavailable"}
    legacy_views = json.loads(json.dumps(workspace["views"]))
    for view in legacy_views:
        if "dataAvailability" in view:
            view["dataAvailability"] = legacy_alias.get(view["dataAvailability"], view["dataAvailability"])
        for widget in view.get("widgets") or []:
            if "dataAvailability" in widget:
                widget["dataAvailability"] = legacy_alias.get(
                    widget["dataAvailability"], widget["dataAvailability"]
                )

    legacy_version_id = "trdv_legacy_pretest"
    store._workspace_versions.setdefault(workspace_id, []).append({
        "id": legacy_version_id,
        "userId": workspace["userId"],
        "strategyId": workspace["strategyId"],
        "strategyVersion": workspace["strategyVersion"],
        "dashboardVersion": 0,
        "generatedBy": "trading_servant",
        "previousVersionId": None,
        "changeSummary": "pre-rename legacy snapshot",
        "views": legacy_views,
        "createdAt": "2026-05-01T00:00:00Z",
        "status": "superseded",
        "changeLog": {
            "changedAt": "2026-05-01T00:00:00Z",
            "changedBy": "trading_servant",
            "reason": "initial generation before full/partial/missing rename",
            "affectedViews": [],
            "affectedWidgets": [],
            "effectEvaluation": "not_evaluated",
            "rollbackAvailable": True,
            "sourceRevisionProposalId": None,
            "rollbackOfVersionId": None,
        },
    })

    rollback = client.post(
        f"/bff/agora/trading-room/workspaces/{workspace_id}/versions/{legacy_version_id}/rollback",
        headers={"Authorization": "Bearer test", "If-Match": etag, "Idempotency-Key": "idem-rollback-legacy"},
        json={"reason": "rollback to pre-rename snapshot"},
    )
    assert rollback.status_code == 200, rollback.text
    rolled_views = rollback.json()["data"]["workspace"]["views"]
    rolled_widgets = [w for v in rolled_views for w in v["widgets"]]
    assert all(w["dataAvailability"] in {"full", "partial", "missing"} for w in rolled_widgets)
    assert all(v["dataAvailability"] in {"full", "partial", "missing"} for v in rolled_views if "dataAvailability" in v)
    assert not any(w["dataAvailability"] in {"complete", "unavailable"} for w in rolled_widgets)
    print("✅ workspace version rollback: legacy complete/unavailable values normalize instead of 422ing")


# ---------------------------------------------------------------------------
# Regression: jsonschema compliance (Fix 1)
# ---------------------------------------------------------------------------

_SCHEMA_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "..", "..", "specs", "agora", "v4", "trading_decision_event.schema.json",
)
_TRADING_INTENT_SCHEMA_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "..", "..", "specs", "agora", "trading_intent.schema.json",
)
_GOVERNED_HANDOFF_SCHEMA_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "..", "..", "specs", "agora", "v15", "governed_intent_handoff.schema.json",
)
_WORKSPACE_SCHEMA_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "..", "..", "specs", "agora", "v8", "trading_room_workspace_v1_7.schema.json",
)


def test_model_dump_exclude_none_passes_schema():
    """model_dump(exclude_none=True) must pass v4 trading_decision_event schema."""
    import jsonschema

    with open(_SCHEMA_PATH) as f:
        schema = json.load(f)
    model = TradingDecisionEvent(**_make_event(event_id="evt-schema-valid"))
    dumped = model.model_dump(exclude_none=True)
    jsonschema.validate(dumped, schema)
    print("✅ schema: model_dump(exclude_none=True) passes v4 trading_decision_event schema")


def test_model_dump_without_exclude_none_emits_null_fields_that_fail_schema():
    """Regression: model_dump() without exclude_none emits null optional fields that violate v4 schema."""
    import jsonschema

    with open(_SCHEMA_PATH) as f:
        schema = json.load(f)
    model = TradingDecisionEvent(**_make_event(event_id="evt-schema-null"))
    dumped = model.model_dump()
    assert dumped.get("dedupe_key") is None, "dedupe_key should be None when not set"
    assert dumped["subject"].get("asset_class") is None, "asset_class should be None when not set"
    try:
        jsonschema.validate(dumped, schema)
        raise AssertionError("Expected schema validation failure due to null optional fields")
    except jsonschema.ValidationError:
        pass
    print("✅ schema: model_dump() emits null optional fields that fail v4 schema (confirms fix is needed)")


# ---------------------------------------------------------------------------
# Regression: D1 safety invariant at store boundary (Fix 2)
# ---------------------------------------------------------------------------

def test_store_rejects_invalid_no_order_route_proof():
    """Store must reject events with no_order_route_proof != 'agora_decision_support_only'."""
    import pytest

    store = make_trading_room_store()
    bad_event = _make_event(event_id="evt-bad-proof")
    bad_event["no_order_route_proof"] = "BROKER_ORDER_ALLOWED"
    with pytest.raises(ValueError, match="D1 safety invariant"):
        store.upsert_decision_event(bad_event)
    print("✅ store: rejects event with BROKER_ORDER_ALLOWED no_order_route_proof (D1 invariant)")


def test_store_rejects_missing_no_order_route_proof():
    """Store must reject events without no_order_route_proof."""
    import pytest

    store = make_trading_room_store()
    bad_event = _make_event(event_id="evt-no-proof")
    del bad_event["no_order_route_proof"]
    with pytest.raises(ValueError, match="D1 safety invariant"):
        store.upsert_decision_event(bad_event)
    print("✅ store: rejects event with missing no_order_route_proof (D1 invariant)")


# ---------------------------------------------------------------------------
# Regression: pagination token semantics (Fix 3)
# ---------------------------------------------------------------------------

def test_store_pagination_no_repeat_on_second_page():
    """next_page_token must not repeat the last item of the previous page."""
    store = make_trading_room_store()
    for i in range(4):
        ev = _make_event(event_id=f"pg-e{i}")
        ev["triggered_at"] = f"2026-06-22T10:0{i}:00Z"
        store.upsert_decision_event(ev)

    page1 = store.list_decision_events(page_size=2)
    assert len(page1["items"]) == 2
    token = page1["page_info"]["next_page_token"]
    assert token is not None, "Expected a next_page_token for page 1"
    last_id_page1 = page1["items"][-1]["decision_event_id"]

    page2 = store.list_decision_events(page_size=2, next_page_token=token)
    page2_ids = [e["decision_event_id"] for e in page2["items"]]
    assert last_id_page1 not in page2_ids, (
        f"Token item {last_id_page1!r} must not repeat in page 2: {page2_ids}"
    )
    assert len(page2["items"]) == 2, f"Expected 2 items on page 2, got {len(page2['items'])}"
    print(f"✅ store: page 2 starts after token {token!r}, no repeat of {last_id_page1!r}")


def test_store_pagination_full_coverage_no_overlap():
    """All items must appear exactly once across paginated pages."""
    store = make_trading_room_store()
    for i in range(6):
        ev = _make_event(event_id=f"cov-e{i}")
        ev["triggered_at"] = f"2026-06-22T10:0{i}:00Z"
        store.upsert_decision_event(ev)

    all_ids = []
    token = None
    for _ in range(10):
        page = store.list_decision_events(page_size=2, next_page_token=token)
        all_ids.extend(e["decision_event_id"] for e in page["items"])
        token = page["page_info"]["next_page_token"]
        if not page["page_info"]["has_more"]:
            break

    assert len(all_ids) == 6, f"Expected 6 unique items across pages, got {len(all_ids)}: {all_ids}"
    assert len(set(all_ids)) == 6, f"Duplicate items found across pages: {all_ids}"
    print("✅ store: all 6 items covered exactly once across paginated pages")


# ---------------------------------------------------------------------------
# Router smoke test
# ---------------------------------------------------------------------------

def test_router_creation_smoke():
    """Router must be creatable without errors."""
    import uuid as _uuid

    def _extract_identity(_auth: str | None, session_cookie: str | None = None) -> dict:
        return {"user_id": "test-user", "tenant_id": "test-tenant"}

    def _require_read_role(_identity: dict) -> None:
        pass

    from fastapi import HTTPException

    def _bff_error(status_code: int, code: str, message: str, reason: str, **kw) -> HTTPException:
        return HTTPException(status_code=status_code, detail={"code": code, "message": message})

    def _utc_now() -> str:
        return "2026-06-22T10:00:00Z"

    router = create_trading_room_router(
        extract_identity=_extract_identity,
        require_read_role=_require_read_role,
        bff_error=_bff_error,
        utc_now=_utc_now,
    )
    routes = [r.path for r in router.routes]
    assert "/bff/agora/trading-room" in routes, f"Missing /bff/agora/trading-room in {routes}"
    assert "/bff/agora/trading-room/decision-events" in routes
    assert "/bff/agora/trading-room/decision-events/{decision_event_id}" in routes
    assert "/bff/agora/trading-room/decision-events/{decision_event_id}/decisions" in routes
    assert "/bff/agora/trading-room/stream" in routes
    assert "/bff/agora/trading-intents/{intent_id}" in routes
    assert "/bff/agora/trading-intents/{intent_id}/handoffs" in routes
    assert "/bff/agora/trading-intents/{intent_id}/withdraw" in routes
    assert "/bff/agora/strategies/{strategy_id}/trading-room/proposals" in routes
    assert "/bff/agora/strategies/{strategy_id}/trading-room/proposals/{proposal_id}" in routes
    assert "/bff/agora/strategies/{strategy_id}/trading-room/proposals/{proposal_id}/accept" in routes
    assert "/bff/agora/trading-room/workspaces/{workspace_id}" in routes
    assert "/bff/agora/trading-room/workspaces/{workspace_id}/layout" in routes
    assert "/bff/agora/trading-room/workspaces/{workspace_id}/views" in routes
    assert "/bff/agora/trading-room/workspaces/{workspace_id}/views/{view_id}" in routes
    assert "/bff/agora/trading-room/workspaces/{workspace_id}/widgets" in routes
    assert "/bff/agora/trading-room/workspaces/{workspace_id}/widgets/{widget_id}" in routes
    assert "/bff/agora/trading-room/workspaces/{workspace_id}/widgets/{widget_id}/revision-proposals" in routes
    assert "/bff/agora/trading-room/widget-revision-proposals/{proposal_id}/accept" in routes
    assert "/bff/agora/trading-room/workspaces/{workspace_id}/versions" in routes
    assert "/bff/agora/trading-room/workspaces/{workspace_id}/versions/{version_id}/rollback" in routes
    print(f"✅ router: created with {len(routes)} routes")
    print(f"   Routes: {sorted(routes)}")


# ---------------------------------------------------------------------------
# Cookie session auth (AG-DYNUI-LIVE-AUTH-002 regression)
#
# Trading Room routes must accept the same cookie-based browser session that
# /bff/me and /bff/management/shell-summary already accept, not only a
# Bearer Authorization header. Live browsers send `credentials: "include"`
# and rely on the `pantheon_session` cookie when no bearer token is issued
# (e.g. dev-login disabled). Before this fix these routes only forwarded the
# Authorization header to extract_identity(), so a valid cookie session
# still got AUTH_REQUIRED.
# ---------------------------------------------------------------------------

def test_get_trading_room_accepts_cookie_session_without_authorization_header():
    store = make_trading_room_store()
    client = _client(store)
    client.cookies.set("pantheon_session", "session-token-abc")
    resp = client.get("/bff/agora/trading-room")
    assert resp.status_code == 200, resp.text
    print("✅ router: GET /bff/agora/trading-room accepts cookie session without Authorization header")


def test_get_trading_room_projects_ready_workshop_strategy():
    store = make_trading_room_store()
    store.upsert_decision_event(_make_event(event_id="evt-ready-projection", strategy_id="strat-ready-001"))
    workshop_store = _ready_workshop_store()
    client = _client(store, workshop_store=workshop_store)

    resp = client.get("/bff/agora/trading-room", headers={"Authorization": "Bearer test"})

    assert resp.status_code == 200, resp.text
    strategies = resp.json()["strategies"]
    assert len(strategies) == 1
    strategy = strategies[0]
    assert strategy["strategy_id"] == "strat-ready-001"
    assert strategy["strategy_spec_registry_id"] == "strat-ready-001"
    assert strategy["readiness_state"] == "ready"
    assert strategy["dashboard_recipe_id"] == "agora-trading-strat-ready-001-wv-ready-001"
    assert strategy["pending_event_counts"]["entry"] == 1
    print("✅ router: ready workshop readiness projects into Trading Room aggregate")


def test_get_trading_room_projects_computed_ready_workshop_strategy():
    store = make_trading_room_store()
    workshop_store = _computed_ready_workshop_store()
    client = _client(store, workshop_store=workshop_store)

    aggregate_resp = client.get("/bff/agora/trading-room", headers={"Authorization": "Bearer test"})
    detail_resp = client.get(
        "/bff/agora/trading-room/strategies/strat-computed-ready-001",
        headers={"Authorization": "Bearer test"},
    )

    assert aggregate_resp.status_code == 200, aggregate_resp.text
    strategies = aggregate_resp.json()["strategies"]
    assert len(strategies) == 1
    assert strategies[0]["strategy_id"] == "strat-computed-ready-001"
    assert strategies[0]["dashboard_recipe_id"] == "agora-trading-strat-computed-ready-001-wv-computed-ready-001"
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()["data"]
    assert detail["strategy_version"] == "wv-computed-ready-001"
    assert detail["highest_ready_gate"] == "trading_room"
    assert detail["evidence_refs"][0]["ref_type"] == "evidence_item"
    print("✅ router: computed readiness from workshop state projects into Trading Room")


def test_get_trading_room_does_not_project_blocked_workshop_strategy():
    store = make_trading_room_store()
    workshop_store = _ready_workshop_store()
    blocked = workshop_store.create_readiness_assessment({
        "assessment_id": "ready-ws-ready-001-blocked",
        "workshop_id": "ws-ready-001",
        "strategy_id": "strat-ready-001",
        "workshop_version_id": "wv-ready-002",
        "strategy_spec_registry_id": "strat-ready-001",
        "assessment_version": 2,
        "highest_ready_gate": "full_validation",
        "gates": [
            {"gate": "preliminary_research", "state": "ready", "requirements": []},
            {"gate": "full_validation", "state": "ready", "requirements": []},
            {"gate": "trading_room", "state": "blocked", "requirements": []},
        ],
        "evidence_refs": [],
        "assessed_at": "2026-06-22T10:00:00Z",
    })
    assert blocked["highest_ready_gate"] == "full_validation"
    client = _client(store, workshop_store=workshop_store)

    resp = client.get("/bff/agora/trading-room", headers={"Authorization": "Bearer test"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["strategies"] == []
    print("✅ router: blocked workshop readiness is not fabricated as a ready Trading Room strategy")


def test_get_trading_room_strategy_returns_ready_projection_detail():
    store = make_trading_room_store()
    workshop_store = _ready_workshop_store()
    client = _client(store, workshop_store=workshop_store)

    resp = client.get(
        "/bff/agora/trading-room/strategies/strat-ready-001",
        headers={"Authorization": "Bearer test"},
    )

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["strategy_id"] == "strat-ready-001"
    assert data["strategy_version"] == "wv-ready-001"
    assert data["workshop_id"] == "ws-ready-001"
    assert data["highest_ready_gate"] == "trading_room"
    assert data["evidence_refs"][0]["ref_id"] == "ev-ws-ready-001"
    print("✅ router: strategy detail exposes readiness, version, and evidence projection")


def test_ready_workshop_projection_is_user_scoped():
    store = make_trading_room_store()
    workshop_store = _ready_workshop_store(user_id="user-owner", tenant_id="tenant-001")
    client = _client(store, user_id="user-other", tenant_id="tenant-001", workshop_store=workshop_store)

    aggregate = client.get("/bff/agora/trading-room", headers={"Authorization": "Bearer test"})
    detail = client.get(
        "/bff/agora/trading-room/strategies/strat-ready-001",
        headers={"Authorization": "Bearer test"},
    )

    assert aggregate.status_code == 200, aggregate.text
    assert aggregate.json()["strategies"] == []
    assert detail.status_code == 404, detail.text
    print("✅ router: ready strategy projection does not leak across users")


def test_list_decision_events_accepts_cookie_session_without_authorization_header():
    store = make_trading_room_store()
    store.upsert_decision_event(_make_event(event_id="evt-cookie-001"))
    client = _client(store)
    client.cookies.set("pantheon_session", "session-token-abc")
    resp = client.get("/bff/agora/trading-room/decision-events")
    assert resp.status_code == 200, resp.text
    print("✅ router: GET decision-events accepts cookie session without Authorization header")


def test_get_trading_room_rejects_request_with_no_credentials():
    store = make_trading_room_store()
    client = _client(store)
    resp = client.get("/bff/agora/trading-room")
    assert resp.status_code == 401, resp.text
    print("✅ router: GET /bff/agora/trading-room rejects request with no Authorization header and no cookie")


# ---------------------------------------------------------------------------
# AG-DYNUI-LIVE-AUTH-003-BFF-500-TRADING-ROOM regression
#
# Production extract_identity() returns bff.models.OperatorIdentity, a
# pydantic BaseModel with attribute access only (no .get()). The test
# fixtures above return plain dicts, which masked handlers that called
# identity.get(...) directly: GET /bff/agora/trading-room and the decision
# POST path raised AttributeError -> unhandled 500 INTERNAL_ERROR against a
# real bearer-authenticated identity, even though /bff/me and
# decision-events (which never call identity.get()) returned 200. Fixed by
# routing every identity field read through _workspace_scope(), which
# already handled both dict and attribute-style identities.
# ---------------------------------------------------------------------------

class _ObjectIdentity:
    """Minimal stand-in for bff.models.OperatorIdentity: attributes only, no .get()."""

    def __init__(self, *, operator_id: str, tenant_id: str) -> None:
        self.operator_id = operator_id
        self.roles = ["operator"]
        self.mfa_verified = True
        self.claims = {"tenant_id": tenant_id}
        self.token_kind = "jwt"


def _object_identity_client(store: TradingRoomStore, *, operator_id: str = "op-001", tenant_id: str = "tenant-001") -> TestClient:
    def _bff_error(status_code: int, code: object, message: str, reason: str, **kw) -> HTTPException:
        code_value = getattr(code, "value", code)
        return HTTPException(
            status_code=status_code,
            detail={"code": code_value, "message": message, "reason": reason, **kw},
        )

    def _extract_identity(_auth: str | None, session_cookie: str | None = None) -> _ObjectIdentity:
        if not _auth and not session_cookie:
            raise _bff_error(401, "AUTH_REQUIRED", "Missing credentials", "no_credentials")
        return _ObjectIdentity(operator_id=operator_id, tenant_id=tenant_id)

    def _require_read_role(_identity: _ObjectIdentity) -> None:
        pass

    def _utc_now() -> str:
        return "2026-06-22T10:00:00Z"

    app = FastAPI()
    app.include_router(
        create_trading_room_router(
            extract_identity=_extract_identity,
            require_read_role=_require_read_role,
            bff_error=_bff_error,
            utc_now=_utc_now,
            trading_room_store=store,
            decision_lock_owner=_lock_owner(),
        )
    )
    return TestClient(app)


def test_get_trading_room_returns_200_for_object_identity_not_just_dict():
    store = make_trading_room_store()
    client = _object_identity_client(store)
    resp = client.get(
        "/bff/agora/trading-room",
        headers={"Authorization": "Bearer op-fe-gate:operator,reviewer,approver:mfa", "X-Tenant-Id": "pantheon-dev"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["user_scope_ref"] == "operator:op-001"
    print("✅ router: GET /bff/agora/trading-room returns 200 for an attribute-style (non-dict) identity")


def test_decide_trading_event_returns_201_for_object_identity_not_just_dict():
    store = make_trading_room_store()
    store.upsert_decision_event({**_make_event(event_id="evt-object-identity-001"), "user_id": "op-001"})
    client = _object_identity_client(store)
    resp = client.post(
        "/bff/agora/trading-room/decision-events/evt-object-identity-001/decisions",
        headers=_write_headers(),
        json={"decision": "approve", "rationale": "test"},
    )
    assert resp.status_code == 201, resp.text
    print("✅ router: POST decisions returns 201 for an attribute-style (non-dict) identity")


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # Direct-run mode: insert service root so relative package imports resolve
    _svc_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
    if _svc_root not in sys.path:
        pass

    test_store_upsert_and_get()
    test_store_list_empty()
    test_store_list_filter_by_kind()
    test_store_list_filter_by_state()
    test_store_record_trader_decision_approve()
    test_store_record_trader_decision_reject()
    test_store_record_trader_decision_defer()
    test_store_intent_upsert_and_get()
    test_store_get_missing_returns_none()
    test_trading_decision_event_model()
    test_trading_decision_event_no_order_route_proof_is_const()
    test_trading_room_aggregate_model()
    test_confidence_and_probability_are_distinct()
    test_ev_gross_cost_net_downside()
    test_all_event_kinds_accepted()
    test_trader_decision_request()
    test_governed_intent_handoff_no_order_route_proof()
    test_approve_decision_persists_schema_valid_trading_intent()
    test_decision_requires_idempotency_key()
    test_submit_handoff_paper_persists_request_only_record()
    test_canary_and_live_handoffs_are_promotion_review_request_only()
    test_handoff_rejects_mismatched_stage_type()
    test_handoff_requires_idempotency_key()
    test_withdraw_marks_pending_handoff_withdrawn()
    test_workspace_proposal_returns_complete_v11_view_set_and_schema_valid()
    test_workspace_proposal_get_and_accept_materializes_active_workspace()
    test_workspace_layout_requires_etag_and_supports_remove_restore()
    test_workspace_view_and_widget_mutations_are_registry_validated()
    test_workspace_rejects_servant_direct_patch_and_code_injection()
    test_workspace_cross_user_read_is_forbidden()
    test_widget_revision_proposal_apply_preserves_before_after_and_records_version()
    test_widget_revision_keep_original_adds_copy_and_rollback_creates_new_version()
    test_model_dump_exclude_none_passes_schema()
    test_model_dump_without_exclude_none_emits_null_fields_that_fail_schema()
    test_store_rejects_invalid_no_order_route_proof()
    test_store_rejects_missing_no_order_route_proof()
    test_store_pagination_no_repeat_on_second_page()
    test_store_pagination_full_coverage_no_overlap()
    test_router_creation_smoke()
    test_get_trading_room_accepts_cookie_session_without_authorization_header()
    test_get_trading_room_projects_ready_workshop_strategy()
    test_get_trading_room_does_not_project_blocked_workshop_strategy()
    test_get_trading_room_strategy_returns_ready_projection_detail()
    test_ready_workshop_projection_is_user_scoped()
    test_get_trading_room_returns_200_for_object_identity_not_just_dict()
    test_decide_trading_event_returns_201_for_object_identity_not_just_dict()
    test_trading_room_write_role_denies_read_only_user()
    print("\n✅ All trading room tests passed.")


def test_trading_room_write_role_denies_read_only_user():
    store = make_trading_room_store()
    client_ro = _client(store, allow_write=False)
    headers = _write_headers("idem-write-deny")

    # Read endpoint should succeed
    resp_get = client_ro.get("/bff/agora/trading-room", headers={"Authorization": "Bearer test"})
    assert resp_get.status_code == 200

    # Write endpoints must be rejected with 403
    resp_prop = client_ro.post(
        "/bff/agora/strategies/strat-001/trading-room/proposals",
        json={"strategyVersion": "V1"},
        headers=headers,
    )
    assert resp_prop.status_code == 403
    assert resp_prop.json()["detail"]["reason"] == "write_role_required"

    resp_accept = client_ro.post(
        "/bff/agora/strategies/strat-001/trading-room/proposals/prop-1/accept",
        headers=headers,
    )
    assert resp_accept.status_code == 403

    resp_decide = client_ro.post(
        "/bff/agora/trading-room/decision-events/evt-001/decisions",
        json={"decision": "approve"},
        headers=headers,
    )
    assert resp_decide.status_code == 403


@pytest.mark.parametrize("decision", ["approve", "modify", "reject", "defer"])
def test_decision_etag_and_intent_reload(decision):
    store = TradingRoomStore()
    store.upsert_decision_event(_make_event(event_id="reload"))
    client = _client(store)
    url = "/bff/agora/trading-room/decision-events/reload"
    before = client.get(url, headers=_write_headers())
    assert before.status_code == 200
    etag = before.headers["etag"]
    page = client.get(url.rsplit("/", 1)[0], headers=_write_headers())
    assert page.headers["etag"]
    assert page.json()["items"][0]["etag"] == etag
    import jsonschema
    with open(_SCHEMA_PATH) as schema_file:
        jsonschema.validate(page.json()["items"][0], json.load(schema_file))
    headers = {**_write_headers("reload"), "If-Match": etag}
    missing = {k: v for k, v in headers.items() if k != "If-Match"}
    assert client.post(url + "/decisions", headers=missing, json={"decision": decision}).status_code == 428
    result = client.post(url + "/decisions", headers=headers, json={"decision": decision})
    assert result.status_code == 201, result.text
    after = _client(store).get(url, headers=_write_headers())
    assert after.headers["etag"] != etag
    stale = client.post(url + "/decisions", headers={**headers, "Idempotency-Key": "stale"}, json={"decision": decision})
    assert stale.status_code == 412
    intent_id = result.json()["data"]["intent_ref"]
    if decision in {"approve", "modify"}:
        assert after.json()["intent_ref"] == intent_id
        with open(_SCHEMA_PATH) as schema_file:
            jsonschema.validate(after.json(), json.load(schema_file))
        aggregate = client.get("/bff/agora/trading-room", headers=headers).json()
        assert aggregate["top_decision_events"][0]["intent_ref"] == intent_id
        detail = _client(store).get(f"/bff/agora/trading-intents/{intent_id}", headers=headers)
        assert detail.status_code == 200
        assert detail.json()["status"] == "draft"
        assert detail.json()["handoffs"] == []
        assert detail.json()["data"]["no_order_route_proof"] == "agora_intent_record_only"
    else:
        assert intent_id is None
        assert "intent_ref" not in after.json()
        assert not store._intents


@pytest.mark.parametrize("foreign", [{"tenant_id": "foreign"}, {"user_id": "foreign"}])
def test_decisions_and_intents_hide_foreign_scope(foreign):
    store = TradingRoomStore()
    store.upsert_decision_event(_make_event(event_id="private"))
    store.upsert_intent(_make_intent())
    client = _client(store, **foreign)
    event_url = "/bff/agora/trading-room/decision-events/private"
    intent_url = "/bff/agora/trading-intents/int-001"
    for url in (event_url, intent_url):
        assert client.get(url, headers=_write_headers()).status_code == 404
    for url, body in (
        (event_url + "/decisions", {"decision": "approve"}),
        (intent_url + "/handoffs", _make_handoff()),
        (intent_url + "/withdraw", None),
    ):
        assert client.post(url, headers=_write_headers(), json=body).status_code == 404
    assert client.get(event_url.rsplit("/", 1)[0], headers=_write_headers()).json()["items"] == []
    aggregate = client.get("/bff/agora/trading-room", headers=_write_headers()).json()
    assert aggregate["top_decision_events"] == []
    assert not any(aggregate["queue_summary"].values())
    assert client.get("/bff/agora/trading-room/strategies/strat-001", headers=_write_headers()).status_code == 404
    assert store.get_decision_event("private")["state"] == "pending_review"
    assert store.get_intent_state("int-001") == "draft"
    assert store.list_handoffs_for_intent("int-001") == []
    assert store._idempotency_keys == {}


def test_unscoped_legacy_records_are_not_public():
    store = TradingRoomStore()
    event = _make_event(event_id="unscoped")
    event.pop("tenant_id")
    store.upsert_decision_event(event)
    intent = _make_intent()
    intent.pop("metadata")
    store.upsert_intent(intent)
    client = _client(store)
    assert client.get("/bff/agora/trading-room/decision-events/unscoped", headers=_write_headers()).status_code == 404
    assert client.get("/bff/agora/trading-intents/int-001", headers=_write_headers()).status_code == 404


def test_scoped_decision_pagination_and_queue_etag():
    store = TradingRoomStore()
    for index, owner in enumerate(["foreign", "user-001", "foreign", "user-001"]):
        store.upsert_decision_event({**_make_event(event_id=str(index)), "user_id": owner})
    client = _client(store)
    url = "/bff/agora/trading-room/decision-events"
    first = client.get(url, params={"page_size": 1}, headers=_write_headers())
    assert [e["decision_event_id"] for e in first.json()["items"]] == ["1"]
    token = first.json()["page_info"]["next_page_token"]
    second = client.get(url, params={"page_size": 1, "next_page_token": token}, headers=_write_headers())
    assert [e["decision_event_id"] for e in second.json()["items"]] == ["3"]
    assert second.json()["page_info"]["has_more"] is False
    result = client.post(url + "/1/decisions", headers={**_write_headers(), "If-Match": first.json()["items"][0]["etag"]}, json={"decision": "approve"})
    assert result.status_code == 201
    assert client.get(url, params={"page_size": 1}, headers=_write_headers()).headers["etag"] != first.headers["etag"]


@pytest.mark.parametrize("stage,kind,queue", [
    ("paper", "paper_execution_request", "paper_execution"),
    ("canary", "promotion_review_request", "promotion_review"),
    ("live", "promotion_review_request", "promotion_review"),
])
def test_handoff_readback_remains_request_only(stage, kind, queue):
    store = TradingRoomStore()
    store.upsert_intent(_make_intent())
    client = _client(store)
    url = "/bff/agora/trading-intents/int-001"
    body = _make_handoff(requested_stage=stage, handoff_type=kind)
    body["state"] = "converted"
    assert client.post(url + "/handoffs", headers=_write_headers("forbidden"), json=body).status_code == 409
    body["state"] = "submitted"
    assert client.post(url + "/handoffs", headers=_write_headers(), json=body).status_code == 202
    detail = _client(store).get(url, headers=_write_headers()).json()
    assert detail["status"] == detail["lifecycle_state"] == "submitted"
    assert detail["meta"]["handoff_count"] == 1
    handoff = detail["handoffs"][0]
    assert handoff["target_queue"] == queue
    assert handoff["state"] == "submitted"
    assert handoff["no_order_route_proof"] == "agora_request_only_no_order_route"
    assert not any(handoff.get(key) for key in ("runtime_binding_ref", "deployment_plan_ref", "order_id"))
    assert client.post(url + "/withdraw", headers=_write_headers("withdraw")).status_code == 200
    detail = _client(store).get(url, headers=_write_headers()).json()
    assert detail["status"] == detail["handoffs"][0]["state"] == "withdrawn"


def test_shadow_handoff_writes_declared_no_trade_decision_lock_without_handoff_queue():
    store = TradingRoomStore()
    store.upsert_decision_event(_make_event(event_id="evt-001"))
    store.upsert_intent(_make_intent("int-shadow"))
    client = _client(store)
    url = "/bff/agora/trading-intents/int-shadow"
    body = _make_handoff(
        intent_id="int-shadow",
        handoff_id="hof-shadow",
        requested_stage="shadow",
        handoff_type="shadow_start",
    )
    resp = client.post(url + "/handoffs", headers=_write_headers("shadow-lock"), json=body)
    assert resp.status_code == 202, resp.text
    data = resp.json()["data"]
    assert data["requested_stage"] == "shadow"
    assert data["execution_observation_kind"] == "declared_no_trade"
    assert data["human_decision_id"].startswith("hdl-")
    assert "target_queue" not in data
    assert store.get_handoff("hof-shadow") is None
    assert store.list_handoffs_for_intent("int-shadow") == []
    assert store.get_intent_state("int-shadow") == "converted"
    lock_resp = client.get(
        "/bff/agora/trading-room/decision-events/evt-001/decision-lock",
        headers=_write_headers("read-lock"),
    )
    assert lock_resp.status_code == 200, lock_resp.text
    lock = lock_resp.json()["data"]
    assert lock["human_decision_id"] == data["human_decision_id"]
    assert lock["execution_observation_kind"] == "declared_no_trade"
    assert lock["arms"]["human_actual"]["execution_observation_kind"] == "declared_no_trade"
    assert lock["arms"]["human_actual"]["action"] == "no_trade"
    assert lock["immutable"] is True


def test_shadow_decision_and_handoff_persist_decided_state_on_copy_on_read_store():
    """Verify shadow decision and shadow intent-handoff persist event state='decided'
    on a copy-on-read store (mirroring PostgresTradingRoomStore._call deep-copy reads)
    and that a subsequent approve returns 409 without creating an intent.
    """
    import copy

    class CopyOnReadTradingRoomStore(TradingRoomStore):
        def get_decision_event(self, decision_event_id: str):
            return copy.deepcopy(super().get_decision_event(decision_event_id))

        def list_decision_events(self, **kwargs):
            return copy.deepcopy(super().list_decision_events(**kwargs))

        def get_intent(self, intent_id: str):
            return copy.deepcopy(super().get_intent(intent_id))

    store = CopyOnReadTradingRoomStore()
    store.upsert_decision_event(_make_event(event_id="evt-cor-decision"))
    client = _client(store)
    decision_url = "/bff/agora/trading-room/decision-events/evt-cor-decision"
    etag = client.get(decision_url, headers=_write_headers()).headers["etag"]

    resp = client.post(
        decision_url + "/decisions",
        headers={**_write_headers("cor-shadow-1"), "If-Match": etag},
        json={"decision": "shadow", "rationale": "track shadow only"},
    )
    assert resp.status_code == 201, resp.text
    persisted = store.get_decision_event("evt-cor-decision")
    assert persisted is not None
    assert persisted["state"] == "decided"
    assert persisted["decision_state"] == "handed_off"
    pending = client.get(
        "/bff/agora/trading-room/decision-events",
        params={"state": "pending_review"},
        headers=_write_headers(),
    ).json()["items"]
    assert pending == []

    # Later approve with updated ETag or wildcard must return 409 and create no intent
    after_etag = client.get(decision_url, headers=_write_headers()).headers["etag"]
    assert after_etag != etag
    approve_after = client.post(
        decision_url + "/decisions",
        headers={**_write_headers("cor-approve-after-shadow"), "If-Match": after_etag},
        json={"decision": "approve"},
    )
    assert approve_after.status_code == 409, approve_after.text
    assert approve_after.json()["detail"]["reason"] == "decision_event_not_actionable"
    assert not store._intents

    # Intent-handoff shadow path on copy-on-read store also persists state='decided'
    store.upsert_decision_event(_make_event(event_id="evt-cor-handoff"))
    intent = _make_intent("int-cor-shadow")
    intent["linked_event_ids"] = ["evt-cor-handoff"]
    store.upsert_intent(intent)
    handoff_resp = client.post(
        "/bff/agora/trading-intents/int-cor-shadow/handoffs",
        headers=_write_headers("cor-handoff-shadow"),
        json=_make_handoff(
            intent_id="int-cor-shadow",
            handoff_id="hof-cor-shadow",
            requested_stage="shadow",
            handoff_type="shadow_start",
        ),
    )
    assert handoff_resp.status_code == 202, handoff_resp.text
    handoff_event = store.get_decision_event("evt-cor-handoff")
    assert handoff_event is not None
    assert handoff_event["state"] == "decided"
    assert handoff_event["decision_state"] == "handed_off"
    approve_after_handoff = client.post(
        "/bff/agora/trading-room/decision-events/evt-cor-handoff/decisions",
        headers={**_write_headers("cor-approve-after-handoff"), "If-Match": "*"},
        json={"decision": "approve"},
    )
    assert approve_after_handoff.status_code == 409, approve_after_handoff.text
    assert approve_after_handoff.json()["detail"]["reason"] == "decision_event_not_actionable"


def test_decision_changed_during_write_returns_412_without_orphan_intent():
    class ConcurrentChangeStore(TradingRoomStore):
        def record_trader_decision(self, event_id, record, **kwargs):
            self._decision_events[event_id]["state"] = "expired"
            return super().record_trader_decision(event_id, record, **kwargs)

    store = ConcurrentChangeStore()
    store.upsert_decision_event(_make_event(event_id="race"))
    client = _client(store)
    url = "/bff/agora/trading-room/decision-events/race"
    etag = client.get(url, headers=_write_headers()).headers["etag"]
    result = client.post(url + "/decisions", headers={**_write_headers(), "If-Match": etag}, json={"decision": "approve"})
    assert result.status_code == 412
    assert not store._intents
    assert not store._trader_decisions


# ---------------------------------------------------------------------------
# AGORA-VIZ-WP3-PROPOSAL-FACTORY-20261207: Generalized strategy-lens & template
# proposal factory validated against pinned widget_registry.v2
# ---------------------------------------------------------------------------

def test_wp3_proposal_factory_supports_multiple_strategy_lenses_pinned_to_v2():
    from integrations.openclaw.skills.agora.trading_room_workspace import (
        STRATEGY_LENS_CONFIGS,
        list_strategy_lenses,
    )
    from services.control_plane.bff.agora.trading_room.routes.common import (
        WorkspaceCompiler,
        _build_strategy_lens_views,
        _build_winner_branch_views,
        _generate_workspace_proposal,
        _validate_view,
    )
    from services.control_plane.bff.agora.widget_registry import (
        DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS,
        registry_file_checksum,
    )

    assert DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS == "widget_registry.v2"
    # WorkspaceCompiler remains a function alias, never a separate compiler service.
    assert WorkspaceCompiler is _generate_workspace_proposal
    assert not isinstance(WorkspaceCompiler, type)

    expected_checksum = registry_file_checksum("widget_registry.v2")
    lenses = list_strategy_lenses()
    assert len(lenses) >= 2
    assert {"winner_branch", "breakout_momentum", "statistical_arbitrage"} <= set(lenses)

    # _build_winner_branch_views delegates to the common strategy-lens factory.
    assert _build_winner_branch_views("strat-compat", "V4") == _build_strategy_lens_views(
        "winner_branch", "strat-compat", "V4"
    )

    for lens_id in lenses:
        gen = _generate_workspace_proposal(
            strategy_id=f"strat-{lens_id}",
            strategy_version="V4",
            proposal_id=f"trp_{lens_id}",
            now="2026-12-07T18:00:00Z",
            personalization_hints={"density": "compact"},
            evidence_refs=["ev-wp3-001"],
            data_freshness={},
            trading_room_ready=True,
            strategy_lens=lens_id,
        )
        assert gen.status == "completed", (lens_id, gen.validation_errors)
        assert gen.proposal is not None
        assert gen.proposal["status"] == "preview"
        assert gen.meta()["registryVersion"] == "widget_registry.v2"
        assert gen.meta()["registryChecksum"] == expected_checksum
        assert gen.meta()["sourceKind"] == "strategy_lens"
        assert gen.meta()["strategyLens"] == lens_id
        assert tuple(v["id"] for v in gen.proposal["views"]) == STRATEGY_LENS_CONFIGS[lens_id].required_view_ids

        _workspace_schema_validate(gen.proposal)
        for idx, view in enumerate(gen.proposal["views"]):
            errs = _validate_view(view, now="2026-12-07T18:00:00Z", path=f"views[{idx}]")
            assert errs == [], (lens_id, errs)


def test_wp3_proposal_factory_rejects_unpinned_or_drifted_registry():
    from services.control_plane.bff.agora.trading_room.routes.common import (
        _generate_workspace_proposal,
    )

    latest_res = _generate_workspace_proposal(
        strategy_id="strat-latest",
        strategy_version="V1",
        proposal_id="trp_latest",
        now="2026-12-07T18:00:00Z",
        personalization_hints={},
        evidence_refs=[],
        data_freshness={},
        trading_room_ready=True,
        strategy_lens="breakout_momentum",
        registry_version="latest",
    )
    assert latest_res.status == "blocked"
    assert latest_res.proposal is None
    assert any(r["state"] == "incompatible_registry" for r in latest_res.resolution_states)

    drifted_res = _generate_workspace_proposal(
        strategy_id="strat-drift",
        strategy_version="V1",
        proposal_id="trp_drift",
        now="2026-12-07T18:00:00Z",
        personalization_hints={},
        evidence_refs=[],
        data_freshness={},
        trading_room_ready=True,
        strategy_lens="breakout_momentum",
        registry_version="widget_registry.v2",
        registry_checksum="sha256:" + "f" * 64,
    )
    assert drifted_res.status == "blocked"
    assert drifted_res.proposal is None
    assert any(r["state"] == "incompatible_registry" for r in drifted_res.resolution_states)


def test_wp3_second_lens_and_installed_template_reuse_canonical_preview_accept_rollback_lifecycle():
    from integrations.openclaw.skills.agora.trading_room_workspace import (
        InstalledWorkspaceTemplateInput,
    )
    from services.control_plane.bff.agora.trading_room.routes.common import (
        _generate_workspace_proposal,
        _placement,
        _widget,
    )
    from services.control_plane.bff.agora.widget_registry import registry_file_checksum

    store = make_trading_room_store()
    client = _client(store)
    scope = {"tenant_id": "tenant-001", "user_id": "user-001"}
    checksum_v2 = registry_file_checksum("widget_registry.v2")

    # 1. Second strategy lens (breakout_momentum) enters canonical preview -> accept -> layout -> rollback.
    lens_gen = _generate_workspace_proposal(
        strategy_id="strat-mom",
        strategy_version="V2",
        proposal_id="trp_mom_001",
        now="2026-12-07T18:00:00Z",
        personalization_hints={},
        evidence_refs=["ev-mom-001"],
        data_freshness={},
        trading_room_ready=True,
        strategy_lens="breakout_momentum",
    )
    assert lens_gen.status == "completed" and lens_gen.proposal is not None
    _workspace_schema_validate(lens_gen.proposal)
    store.upsert_workspace_proposal(
        lens_gen.proposal,
        tenant_id=scope["tenant_id"],
        user_id=scope["user_id"],
        generation_meta=lens_gen.meta(),
    )

    # Preview proposal must NOT materialize an active workspace before accept.
    assert store.get_workspace_for_strategy("strat-mom", **scope) is None

    get_resp = client.get(
        "/bff/agora/strategies/strat-mom/trading-room/proposals/trp_mom_001",
        headers={"Authorization": "Bearer test"},
    )
    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.json()["meta"]["generator"]["strategyLens"] == "breakout_momentum"
    assert get_resp.json()["meta"]["generator"]["registryVersion"] == "widget_registry.v2"

    accept_resp = client.post(
        "/bff/agora/strategies/strat-mom/trading-room/proposals/trp_mom_001/accept",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-{uuid.uuid4()}", "If-Match": '"tr-workspace:none"'},
        json={"expectedStatus": "preview"},
    )
    assert accept_resp.status_code == 200, accept_resp.text
    ws_v1 = accept_resp.json()["data"]["workspace"]
    ws_id = ws_v1["id"]
    etag_v1 = accept_resp.headers["etag"]
    assert ws_v1["dashboardVersion"] == 1
    assert ws_v1["activeViewId"] == "strategy_overview"
    assert [v["id"] for v in ws_v1["views"]] == [
        "strategy_overview",
        "breakout_setups",
        "positions_execution",
        "evidence_monitoring",
    ]
    _workspace_schema_validate(ws_v1)

    # 2. Installed Library Workspace Template enters the exact same preview -> accept -> rollback lifecycle.
    template = InstalledWorkspaceTemplateInput(
        template_id="tmpl-stat-arb-desk",
        release_id="librel_stat_arb_1_0_0",
        release_version="1.0.0",
        registry_version="widget_registry.v2",
        registry_checksum=checksum_v2,
        publication_state="published",
        parameter_slots={"window": {"default": "30d", "required": False}},
        views=(
            {
                "id": "installed_spread_desk",
                "title": "Installed Spread Desk",
                "purpose": "Monitor spread z-score and pending decisions from an installed template.",
                "order": 1,
                "layoutTemplate": "installed_spread_grid",
                "rationale": "Installed Library template view.",
                "widgets": [
                    _widget(
                        wid="tpl_spread_zscore",
                        widget_type="spread_zscore",
                        title="Spread Z-Score",
                        purpose="Track standardized pair spreads.",
                        why_included="Core template widget.",
                        data_source="stats.cointegration",
                        chart_kind="line",
                        placement=_placement(0, 0, 6, 4),
                        interactions=["open_strategy", "request_widget_revision"],
                        query_filters={"strategyId": "author-old-strat", "strategyVersion": "V0"},
                    ),
                    _widget(
                        wid="tpl_decision_queue",
                        widget_type="signal_decision_queue",
                        title="Signal Decision Queue",
                        purpose="Review triggered pair decisions.",
                        why_included="Core template decision queue.",
                        data_source="agora.trading.events",
                        chart_kind="table",
                        placement=_placement(6, 0, 6, 4),
                        interactions=["open_strategy", "request_widget_revision"],
                        query_filters={"strategyId": "author-old-strat", "strategyVersion": "V0"},
                    ),
                ],
            },
        ),
    )

    tpl_gen = _generate_workspace_proposal(
        strategy_id="strat-mom",
        strategy_version="V3",
        proposal_id="trp_tpl_001",
        now="2026-12-07T18:05:00Z",
        personalization_hints={},
        evidence_refs=["ev-tpl-001"],
        data_freshness={},
        trading_room_ready=True,
        installed_template=template,
        recipient_bindings={"window": "45d"},
    )
    assert tpl_gen.status == "completed" and tpl_gen.proposal is not None
    _workspace_schema_validate(tpl_gen.proposal)
    assert tpl_gen.meta()["sourceKind"] == "library_template"
    assert tpl_gen.meta()["templateRef"]["releaseId"] == "librel_stat_arb_1_0_0"
    tpl_widget = tpl_gen.proposal["views"][0]["widgets"][0]
    assert tpl_widget["query"]["filters"]["strategyId"] == "strat-mom"
    assert tpl_widget["query"]["filters"]["strategyVersion"] == "V3"
    assert tpl_widget["query"]["window"] == "45d"

    store.upsert_workspace_proposal(
        tpl_gen.proposal,
        tenant_id=scope["tenant_id"],
        user_id=scope["user_id"],
        generation_meta={**tpl_gen.meta(), "workspaceId": ws_id},
    )

    # Generating & storing the template preview must NOT mutate active workspace v1!
    ws_before_accept = client.get(
        f"/bff/agora/trading-room/workspaces/{ws_id}",
        headers={"Authorization": "Bearer test"},
    )
    assert ws_before_accept.status_code == 200
    assert ws_before_accept.headers["etag"] == etag_v1
    assert ws_before_accept.json()["data"]["dashboardVersion"] == 1
    assert [v["id"] for v in ws_before_accept.json()["data"]["views"]] == [
        "strategy_overview",
        "breakout_setups",
        "positions_execution",
        "evidence_monitoring",
    ]

    # Explicit accept applies template proposal as dashboardVersion 2.
    accept_tpl = client.post(
        "/bff/agora/strategies/strat-mom/trading-room/proposals/trp_tpl_001/accept",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-{uuid.uuid4()}", "If-Match": etag_v1},
        json={"expectedStatus": "preview"},
    )
    assert accept_tpl.status_code == 200, accept_tpl.text
    ws_v2 = accept_tpl.json()["data"]["workspace"]
    etag_v2 = accept_tpl.headers["etag"]
    assert ws_v2["dashboardVersion"] == 2
    assert [v["id"] for v in ws_v2["views"]] == ["installed_spread_desk"]
    _workspace_schema_validate(ws_v2)

    # Versions list contains v1 and v2; rollback restores breakout_momentum v1 cleanly as v3.
    versions_resp = client.get(
        f"/bff/agora/trading-room/workspaces/{ws_id}/versions",
        headers={"Authorization": "Bearer test"},
    )
    assert versions_resp.status_code == 200
    versions = versions_resp.json()["data"]
    assert len(versions) == 2
    v1_id = versions[0]["id"]

    rollback_resp = client.post(
        f"/bff/agora/trading-room/workspaces/{ws_id}/versions/{v1_id}/rollback",
        headers={
            "Authorization": "Bearer test",
            "If-Match": etag_v2,
            "Idempotency-Key": f"idem-{uuid.uuid4()}",
        },
        json={"reason": "restore breakout_momentum workspace"},
    )
    assert rollback_resp.status_code == 200, rollback_resp.text
    ws_v3 = rollback_resp.json()["data"]["workspace"]
    assert ws_v3["dashboardVersion"] == 3
    assert [v["id"] for v in ws_v3["views"]] == [
        "strategy_overview",
        "breakout_setups",
        "positions_execution",
        "evidence_monitoring",
    ]


def test_wp3_proposal_generation_never_mutates_active_workspace_and_blocks_denied_access():
    from services.control_plane.bff.agora.trading_room.routes.common import (
        _generate_workspace_proposal,
        _workspace_data_freshness,
    )

    store = make_trading_room_store()
    client = _client(store)

    # Materialize active Winner Branch workspace v1.
    initial_proposal = _create_proposal(client)
    ws_v1, etag_v1 = _accept_workspace(client, initial_proposal)
    ws_id = ws_v1["id"]

    # Generating another HTTP preview proposal must not mutate active workspace v1.
    second_proposal = _create_proposal(client)
    assert second_proposal["status"] == "preview"
    ws_check = client.get(
        f"/bff/agora/trading-room/workspaces/{ws_id}",
        headers={"Authorization": "Bearer test"},
    )
    assert ws_check.status_code == 200
    assert ws_check.headers["etag"] == etag_v1
    assert ws_check.json()["data"]["dashboardVersion"] == 1
    assert len(
        client.get(
            f"/bff/agora/trading-room/workspaces/{ws_id}/versions",
            headers={"Authorization": "Bearer test"},
        ).json()["data"]
    ) == 1

    # Access-context denial blocks proposal before apply with clear resolution states.
    denied = _generate_workspace_proposal(
        strategy_id="strat-wb",
        strategy_version="V5",
        proposal_id="trp_denied",
        now="2026-12-07T18:10:00Z",
        personalization_hints={},
        evidence_refs=[],
        data_freshness={},
        trading_room_ready=True,
        strategy_lens="statistical_arbitrage",
        allowed_data_sources=["agora.strategy.summary", "agora.trading.events"],
    )
    assert denied.status == "blocked"
    assert denied.proposal is None
    assert any(r["state"] == "denied_data_source" for r in denied.resolution_states)

    # Caller-forged dataFreshness for non-Winner-Branch v2 sources is forced to wired=False.
    freshness = _workspace_data_freshness(
        store=store,
        strategy_id="strat-wb",
        evidence_refs=[],
        reported={
            "market.ohlcv": {"status": "full", "wired": True, "rowCount": 500},
            "stats.cointegration": {"status": "full", "wired": True, "rowCount": 500},
            "stats.regime": {"status": "full", "wired": True, "rowCount": 500},
        },
        tenant_id="tenant-001",
        user_id="user-001",
    )
    for src in ("market.ohlcv", "stats.cointegration", "stats.regime"):
        assert freshness[src]["wired"] is False
        assert freshness[src]["rowCount"] == 0


def test_workspace_proposal_rejects_string_installed_template_with_400():
    client = _client(make_trading_room_store())
    resp = client.post(
        "/bff/agora/strategies/strat-tpl-str-001/trading-room/proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-proposal-{uuid.uuid4()}"},
        json={"strategyVersion": "V4", "installedTemplate": "tpl-123"},
    )
    assert resp.status_code == 400, resp.text


def test_workspace_proposal_forwards_lens_template_and_bindings(monkeypatch):
    import sys

    from bff.agora.trading_room.service import TradingRoomService

    svc_mod = sys.modules[TradingRoomService.__module__]
    captured: dict = {}
    real = svc_mod._generate_workspace_proposal

    def spy(**kw):
        captured.update(kw)
        return real(**kw)

    monkeypatch.setattr(svc_mod, "_generate_workspace_proposal", spy)
    client = _client(make_trading_room_store())
    resp = client.post(
        "/bff/agora/strategies/strat-fwd-001/trading-room/proposals",
        headers={"Authorization": "Bearer test", "Idempotency-Key": f"idem-proposal-{uuid.uuid4()}"},
        json={
            "strategyVersion": "V4",
            "strategyLens": "risk",
            "installedTemplate": {"template_id": "tpl-1"},
            "recipientBindings": {"slot": "x"},
        },
    )
    assert captured, resp.text
    assert captured["strategy_lens"] == "risk"
    assert captured["installed_template"] == {"template_id": "tpl-1"}
    assert captured["recipient_bindings"] == {"slot": "x"}


def test_workspace_add_refuses_conflicting_or_malformed_chart_version_and_adapter():
    from .test_library_entitlement import _conflicting_chart_payloads

    client = _client(make_trading_room_store())
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    view_id = workspace["views"][0]["id"]
    for i, (patch, payload) in enumerate(_conflicting_chart_payloads()):
        if patch is None:
            continue
        added = client.post(
            f"/bff/agora/trading-room/workspaces/{workspace['id']}/widgets",
            headers={"Authorization": "Bearer test", "If-Match": etag, "Idempotency-Key": f"idem-conflict-{i}"},
            json={"viewId": view_id, "widgetSpec": {**payload, "id": f"conflict_{i}", "dataAvailability": "full"}},
        )
        assert added.status_code == 422, (patch, added.text)


def test_workspace_add_refuses_malformed_widget22_containers_without_write():
    from .test_library_entitlement import _BAD_CONTAINERS22, _widget22

    client = _client(make_trading_room_store())
    workspace, etag = _accept_workspace(client, _create_proposal(client))
    url = f"/bff/agora/trading-room/workspaces/{workspace['id']}"
    auth = {"Authorization": "Bearer test"}
    before = client.get(url, headers=auth).json()["data"]
    for i, (field, value) in enumerate(_BAD_CONTAINERS22):
        added = client.post(
            f"{url}/widgets",
            headers={**auth, "If-Match": etag, "Idempotency-Key": f"idem-container-{i}"},
            json={"viewId": workspace["views"][0]["id"], "widgetSpec": {
                **_widget22(**{field: value}), "id": f"container_{i}", "dataAvailability": "full"}},
        )
        assert added.status_code == 422, (field, value, added.text)
    assert client.get(url, headers=auth).json()["data"] == before


def test_decision_and_shadow_handoff_not_blocked_by_library_quota_and_replay_without_orphan_or_duplicate_lock(
    monkeypatch,
):
    from . import library_budgets as B

    store = TradingRoomStore()
    store.upsert_decision_event(_make_event(event_id="evt-dec-001"))
    store.upsert_decision_event(_make_event(event_id="evt-001"))
    store.upsert_intent(_make_intent("int-shadow"))
    store.upsert_intent(_make_intent("int-wd"))
    client = _client(store)

    # Seed 1 Workspace proposal so user dailyMutations == 1.
    seed_prop = client.post(
        "/bff/agora/strategies/strat-quota-seed/trading-room/proposals",
        headers=_write_headers("k-seed-prop"),
        json={"strategyVersion": "V4"},
    )
    assert seed_prop.status_code == 201, seed_prop.text
    assert store.library_quota_snapshot("tenant-001", "user-001", "2026-06-22T10:00:00Z")["dailyMutations"] == 1

    # 1) Exhaust daily mutations cap (1/1): Workspace proposal refuses 429, decision reject succeeds 201 & replays 201.
    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 1)
    ws_refused = client.post(
        "/bff/agora/strategies/strat-quota-neg/trading-room/proposals",
        headers=_write_headers("k-ws-neg-daily"),
        json={"strategyVersion": "V4"},
    )
    assert ws_refused.status_code == 429
    assert ws_refused.json()["detail"]["reason"] == "library_daily_quota_exceeded"

    lock_url = "/bff/agora/trading-room/decision-events/evt-dec-001/decision-lock"
    assert client.get(lock_url, headers=_write_headers("k-lock-before")).status_code == 404

    dec_url = "/bff/agora/trading-room/decision-events/evt-dec-001/decisions"
    dec_body = {"decision": "reject", "rationale": "reject under exhausted lib quota"}
    dec1 = client.post(dec_url, headers=_write_headers("k-dec-reject"), json=dec_body)
    assert dec1.status_code == 201, dec1.text
    assert client.get(lock_url, headers=_write_headers("k-lock-after")).json()["data"]["human_decision_id"] == (
        dec1.json()["data"]["human_decision_id"]
    )
    assert store.get_decision_event("evt-dec-001")["state"] == "decided"
    assert store.library_quota_snapshot("tenant-001", "user-001", "2026-06-22T10:00:00Z")["dailyMutations"] == 1

    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 200)
    dec2 = client.post(dec_url, headers=_write_headers("k-dec-reject"), json=dec_body)
    assert dec2.status_code == 201, dec2.text
    assert dec2.json()["data"] == dec1.json()["data"]

    # 2) Set user retained bytes cap to 1: Workspace proposal refuses 429, shadow handoff succeeds 202 with evt-001
    #    and replays 202 without creating a duplicate evt-001:shadow:int-shadow lock.
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 1)
    ws_bytes_refused = client.post(
        "/bff/agora/strategies/strat-quota-neg2/trading-room/proposals",
        headers=_write_headers("k-ws-neg-bytes"),
        json={"strategyVersion": "V4"},
    )
    assert ws_bytes_refused.status_code == 429
    assert ws_bytes_refused.json()["detail"]["reason"] == "library_quota_reached"

    handoff_url = "/bff/agora/trading-intents/int-shadow/handoffs"
    handoff_body = _make_handoff(
        intent_id="int-shadow",
        handoff_id="hof-shadow",
        requested_stage="shadow",
        handoff_type="shadow_start",
    )
    sh1 = client.post(handoff_url, headers=_write_headers("k-shadow-1"), json=handoff_body)
    assert sh1.status_code == 202, sh1.text
    assert sh1.json()["data"]["decision_event_id"] == "evt-001"
    assert store.get_intent_state("int-shadow") == "converted"
    assert client.get(
        "/bff/agora/trading-room/decision-events/evt-001/decision-lock",
        headers=_write_headers("k-read-evt1"),
    ).json()["data"]["human_decision_id"] == sh1.json()["data"]["human_decision_id"]
    assert client.get(
        "/bff/agora/trading-room/decision-events/evt-001:shadow:int-shadow/decision-lock",
        headers=_write_headers("k-read-dup"),
    ).status_code == 404

    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)
    sh2 = client.post(handoff_url, headers=_write_headers("k-shadow-1"), json=handoff_body)
    assert sh2.status_code == 202, sh2.text
    assert sh2.json()["data"] == sh1.json()["data"]
    assert client.get(
        "/bff/agora/trading-room/decision-events/evt-001:shadow:int-shadow/decision-lock",
        headers=_write_headers("k-read-dup-after"),
    ).status_code == 404

    # 3) Withdraw also stays outside Library quota under both exhausted caps.
    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 1)
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 1)
    wd1 = client.post("/bff/agora/trading-intents/int-wd/withdraw", headers=_write_headers("k-wd-1"))
    assert wd1.status_code == 200, wd1.text
    wd2 = client.post("/bff/agora/trading-intents/int-wd/withdraw", headers=_write_headers("k-wd-1"))
    assert wd2.status_code == 200, wd2.text
    assert wd2.json()["data"] == wd1.json()["data"]


def test_paper_book_readback_ledger_facts_parity_and_bounds():
    """AGORA-PNL-LEDGER-FACTS-READERS-20261221: paper_book_readback reads account_facts."""
    from services.control_plane.bff.agora.trading_room.paper_book_readback import (
        BindingTelemetryReadClient,
        BrokerPaperBookOrderClient,
        _derive_positions_from_fills,
        build_trader_paper_book_readback,
    )
    from services.control_plane.bff.management_read_models.trading_performance import (
        extract_binding_ledger_performance,
    )

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-pb"
    user_id = "user-pb"
    persona_id = "persona-pb"
    pool_id = "pool-pb"
    runtime_id = "rt-pb-1"
    binding_id = "rb-pb-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }
    book_record = {
        "tenant_id": tenant_id,
        "agora_user_id": user_id,
        "servant_persona_id": persona_id,
        "capital_pool_id": pool_id,
        "persona_capital_binding_id": "pcb-pb",
        "runtime_binding_id": binding_id,
        "runtime_id": runtime_id,
        "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
        "runtime_binding": binding,
    }

    class _EmptyStore:
        def list_intents_for_trader(self, **_kw):
            return []

        def list_handoffs_for_trader(self, **_kw):
            return []

        def list_intents(self, **_kw):
            return []

        def list_handoffs(self, **_kw):
            return []

    class _NoLockOwner:
        def list_decision_locks(self, **_kw):
            return []

    class _StubBroker(BrokerPaperBookOrderClient):
        def list_paper_orders(self, *, capital_pool_id, limit=200):
            return {"status": "ok", "orders": [], "source": "stub", "unavailable_reason": None}

    def _readback(raw):
        class _RS:
            def get_telemetry_summary(self, rid):
                return raw if rid == runtime_id else None

        return build_trader_paper_book_readback(
            store=_EmptyStore(),
            decision_lock_owner=_NoLockOwner(),
            tenant_id=tenant_id,
            user_id=user_id,
            broker_order_client=_StubBroker(),
            binding_telemetry_client=BindingTelemetryReadClient(get_read_store=lambda: _RS()),
            paper_book_reader=lambda *_a, **_kw: book_record,
            utc_now=lambda: snap,
        )

    # Flat + fees + legacy decoys ignored, matches Management exactly
    flat_raw = {
        "tenant_id": tenant_id,
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "capital_pool_id": pool_id,
        "persona_id": persona_id,
        "positions_source": "ledger_book",
        "realized_pnl": 99999.0,
        "unrealized_pnl": 88888.0,
        "positions": [],
        "ledger_book": {
            "revision": 7,
            "event_time": "2026-12-12T02:00:00Z",
            "binding_id": binding_id,
            "paper_account": {
                "tenant_id": tenant_id,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "deployment_mode": "paper",
            },
            "account_facts": {
                "initial_cash": 100_000.0,
                "cash": 101_905.277125,
                "fill_count": 3,
                "ledger_revision": 7,
                "realized_pnl": 2000.0,
                "total_costs": 94.722875,
                "positions": [],
                "binding_lineage": [binding_id],
                "unavailable_reason": None,
            },
            "refusal": None,
        },
        "quarter_equity_observations": [
            {
                "runtime_id": runtime_id,
                "binding_id": binding_id,
                "status": "known",
                "valuation_method": "fill_cash_ledger_mark_to_market",
                "as_of": "2026-12-12T02:00:00Z",
                "initial_cash": 100_000.0,
                "equity": 101_905.277125,
                "pnl": 1905.277125,
                "cash": 101_905.277125,
                "fill_count": 3,
                "currency": "TWD",
                "period_start_at": "2026-10-01T00:00:00Z",
            }
        ],
    }
    bt = _readback(flat_raw)["binding_telemetry"]
    mgmt = extract_binding_ledger_performance(binding, flat_raw, snapshot_at=snap)
    assert bt["realized_pnl"] == mgmt["realized_pnl"] == pytest.approx(1905.277125, abs=1e-6)
    assert bt["unrealized_pnl"] == mgmt["unrealized_pnl"] == 0.0
    assert bt["currency"] == "TWD" and bt["ledger_revision"] == 7

    # Refused book -> unavailable
    refused_raw = {
        **flat_raw,
        "positions_source": "ledger_book_unavailable",
        "ledger_book": {
            **flat_raw["ledger_book"],
            "refusal": {"code": "paper_ledger_persist_error", "at": "2026-12-12T02:05:00Z"},
        },
    }
    rb_ref = _readback(refused_raw)
    assert rb_ref["binding_telemetry"]["realized_pnl"] is None
    assert rb_ref["binding_telemetry"]["unrealized_pnl"] is None
    assert rb_ref["binding_telemetry"]["ledger_pnl_unavailable_reason"] == "paper_ledger_persist_error"
    assert rb_ref["positions"] == []

    # read_surface enforces pool & binding scope mismatch
    class _MismatchRS:
        def get_telemetry_summary(self, _rid):
            return {**flat_raw, "capital_pool_id": "other-pool"}

    client = BindingTelemetryReadClient(get_read_store=lambda: _MismatchRS())
    pool_mm = client.get_binding_telemetry(
        tenant_id=tenant_id, runtime_id=runtime_id, runtime_binding_id=binding_id, capital_pool_id=pool_id
    )
    assert pool_mm["available"] is False and pool_mm["unavailable_reason"] == "telemetry_pool_mismatch"

    class _BindingMismatchRS:
        def get_telemetry_summary(self, _rid):
            return {**flat_raw, "runtime_binding_id": "rb-other"}

    client_b = BindingTelemetryReadClient(get_read_store=lambda: _BindingMismatchRS())
    bid_mm = client_b.get_binding_telemetry(
        tenant_id=tenant_id, runtime_id=runtime_id, runtime_binding_id=binding_id, capital_pool_id=pool_id
    )
    assert bid_mm["available"] is False and bid_mm["unavailable_reason"] == "telemetry_binding_mismatch"

    # Conflicting binding_id vs runtime_binding_id rejected by both client and readback
    class _ConflictBindingRS:
        def get_telemetry_summary(self, _rid):
            return {**flat_raw, "binding_id": "rb-conflict"}

    conflict_resp = BindingTelemetryReadClient(get_read_store=lambda: _ConflictBindingRS()).get_binding_telemetry(
        tenant_id=tenant_id, runtime_id=runtime_id, runtime_binding_id=binding_id, capital_pool_id=pool_id
    )
    assert conflict_resp["available"] is False and conflict_resp["unavailable_reason"] == "telemetry_binding_mismatch"

    # Missing account valuation + one unmarked position -> explicit unavailable status & reasons
    partial_val_raw = {
        **flat_raw,
        "quarter_equity_observations": [],
        "_currency_by_symbol": {"2330.TW": "TWD", "2317.TW": "TWD"},
        "ledger_book": {
            **flat_raw["ledger_book"],
            "account_facts": {
                **flat_raw["ledger_book"]["account_facts"],
                "positions": [
                    {"instrument_id": "eq:2330", "symbol": "2330.TW", "kind": "cash_share", "quantity": 10.0, "realized_pnl": 0.0, "costs": 30.495},
                    {"instrument_id": "eq:2317", "symbol": "2317.TW", "kind": "cash_share", "quantity": 5.0, "realized_pnl": 0.0, "costs": 9.505},
                ],
            },
        },
        "positions": [
            {"instrument_id": "eq:2330", "symbol": "2330.TW", "kind": "cash_share", "quantity": 10.0, "mark_price": 110.0, "unrealized_pnl": 100.0, "currency": "TWD"},
            {"instrument_id": "eq:2317", "symbol": "2317.TW", "kind": "cash_share", "quantity": 5.0, "unrealized_pnl": None, "mark_unavailable_reason": "missing_mark", "currency": "TWD"},
        ],
    }
    rb_pv = _readback(partial_val_raw)
    assert rb_pv["binding_telemetry"]["ledger_pnl_status"] == "unavailable"
    assert rb_pv["binding_telemetry"]["ledger_pnl_unavailable_reason"] == "missing_pnl"
    assert rb_pv["binding_telemetry"]["unrealized_pnl"] is None
    pos_map = {p["symbol"]: p for p in rb_pv["positions"]}
    assert pos_map["2330.TW"]["pnl_status"] == "available"
    assert pos_map["2330.TW"]["unrealized_pnl"] == 100.0
    assert pos_map["2317.TW"]["pnl_status"] == "unavailable"
    assert pos_map["2317.TW"]["unrealized_pnl"] is None
    assert pos_map["2317.TW"]["pnl_unavailable_reason"] == "missing_mark"
    assert pos_map["2317.TW"]["realized_pnl"] == pytest.approx(-9.505, abs=1e-6)

    # Broker-fill-only fallback never fabricates 0.0 unrealized_pnl
    derived = _derive_positions_from_fills(
        [{"symbol": "2330.TW", "side": "Buy", "fill_qty": 100.0, "fill_price": 980.0, "filled_at": snap, "fill_id": "f1"}],
        telemetry_positions={},
        capital_pool_id=pool_id,
        runtime_binding_id=binding_id,
        runtime_id=runtime_id,
        servant_persona_id=persona_id,
        ledger_pnl_unavailable_reason="ledger_book_missing",
    )
    assert len(derived) == 1
    assert derived[0]["unrealized_pnl"] is None
    assert derived[0]["realized_pnl"] is None
    assert derived[0]["pnl_status"] == "unavailable"
    assert derived[0]["pnl_unavailable_reason"] == "ledger_book_missing"

    # BrokerPaperBookOrderClient clamps limit <= 500
    seen_urls = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return b'{"orders": []}'

    order_client = BrokerPaperBookOrderClient(
        base_url="http://broker.local",
        timeout_seconds=1.5,
        urlopen=lambda req, timeout: (seen_urls.append((req.full_url, timeout)), _Resp())[1],
    )
    order_client.list_paper_orders(capital_pool_id=pool_id, limit=5000)
    assert len(seen_urls) == 1
    assert "limit=500" in seen_urls[0][0]
    assert seen_urls[0][1] == 1.5

    # R2: same-symbol eq:2330 (net 10) and ssf:QFF:202612 (net -9) stay separate; cash fill only merges into eq:2330;
    # missing mark_price rejects unrealized_pnl=777; runtime_binding.id rejects old ledger; obs currency conflict rejected.
    dual_inst_raw = {
        **flat_raw,
        "_currency_by_symbol": {"2330.TW": "TWD"},
        "ledger_book": {
            **flat_raw["ledger_book"],
            "account_facts": {
                **flat_raw["ledger_book"]["account_facts"],
                "positions": [
                    {"instrument_id": "eq:2330", "symbol": "2330.TW", "kind": "cash_share", "quantity": 10.0, "realized_pnl": 15.0, "costs": 5.0},
                    {"instrument_id": "ssf:QFF:202612", "symbol": "2330.TW", "kind": "stock_future", "contract_month": "202612", "multiplier": 2000.0, "quantity": 1.0, "realized_pnl": 0.0, "costs": 9.0},
                ],
            },
        },
        "positions": [
            {"instrument_id": "eq:2330", "symbol": "2330.TW", "kind": "cash_share", "quantity": 10.0, "unrealized_pnl": 777.0, "currency": "TWD"},
            {"instrument_id": "ssf:QFF:202612", "symbol": "2330.TW", "kind": "stock_future", "contract_month": "202612", "multiplier": 2000.0, "quantity": 1.0, "mark_price": 100.0, "unrealized_pnl": 0.0, "currency": "TWD"},
        ],
    }

    class _DualFillBroker(BrokerPaperBookOrderClient):
        def list_paper_orders(self, *, capital_pool_id, limit=200):
            return {
                "status": "ok",
                "orders": [{
                    "order_id": "ord-eq-only",
                    "client_order_id": "sig-eq-only",
                    "capital_pool_id": capital_pool_id,
                    "symbol": "2330.TW",
                    "side": "Buy",
                    "qty": 10.0,
                    "fill_qty": 10.0,
                    "fill_price": 100.0,
                    "status": "filled",
                    "filled_at": "2026-12-12T01:30:00Z",
                }],
                "source": "stub",
                "unavailable_reason": None,
            }

    class _DualRS:
        def get_telemetry_summary(self, rid):
            return dual_inst_raw if rid == runtime_id else None

    rb_dual = build_trader_paper_book_readback(
        store=_EmptyStore(),
        decision_lock_owner=_NoLockOwner(),
        tenant_id=tenant_id,
        user_id=user_id,
        broker_order_client=_DualFillBroker(),
        binding_telemetry_client=BindingTelemetryReadClient(get_read_store=lambda: _DualRS()),
        paper_book_reader=lambda *_a, **_kw: book_record,
        utc_now=lambda: snap,
    )
    by_inst = {p["instrument_id"]: p for p in rb_dual["positions"]}
    assert set(by_inst) == {"eq:2330", "ssf:QFF:202612"}
    assert by_inst["eq:2330"]["realized_pnl"] == 10.0
    assert by_inst["eq:2330"]["unrealized_pnl"] is None
    assert by_inst["eq:2330"]["pnl_status"] == "unavailable"
    assert by_inst["eq:2330"]["pnl_unavailable_reason"] == "mark_price_unavailable"
    assert "ord-eq-only" in by_inst["eq:2330"]["broker_order_ids"]
    assert by_inst["ssf:QFF:202612"]["realized_pnl"] == -9.0
    assert by_inst["ssf:QFF:202612"]["kind"] == "stock_future"
    assert "ord-eq-only" not in by_inst["ssf:QFF:202612"]["broker_order_ids"]

    new_id_book = {
        "tenant_id": tenant_id,
        "agora_user_id": user_id,
        "servant_persona_id": persona_id,
        "capital_pool_id": pool_id,
        "persona_capital_binding_id": "pcb-pb",
        "runtime_id": runtime_id,
        "starting_capital": {"amount": 100_000.0, "currency": "TWD"},
        "runtime_binding": {
            "runtime_id": runtime_id,
            "id": "rb-NEW",
            "persona_id": persona_id,
            "capital_pool_id": pool_id,
            "deployment_stage": "paper",
            "status": "active",
            "tenant_id": tenant_id,
        },
    }

    class _FlatRS:
        def get_telemetry_summary(self, rid):
            return flat_raw if rid == runtime_id else None

    rb_new_id = build_trader_paper_book_readback(
        store=_EmptyStore(),
        decision_lock_owner=_NoLockOwner(),
        tenant_id=tenant_id,
        user_id=user_id,
        broker_order_client=_StubBroker(),
        binding_telemetry_client=BindingTelemetryReadClient(get_read_store=lambda: _FlatRS()),
        paper_book_reader=lambda *_a, **_kw: new_id_book,
        utc_now=lambda: snap,
    )
    assert rb_new_id["binding_telemetry"]["available"] is False
    assert rb_new_id["binding_telemetry"]["unavailable_reason"] == "telemetry_binding_mismatch"
    assert rb_new_id["binding_telemetry"]["realized_pnl"] is None

    obs_conflict_raw = {
        **flat_raw,
        "pnl_at": "2026-12-12T01:00:00Z",
        "pnl_currency": "TWD",
        "quarter_equity_observations": [
            {**flat_raw["quarter_equity_observations"][0], "currency": "USD"}
        ],
    }
    bt_oc = _readback(obs_conflict_raw)["binding_telemetry"]
    assert bt_oc["ledger_pnl_status"] == "unavailable"
    assert bt_oc["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
    assert bt_oc["realized_pnl"] is None and bt_oc["currency"] is None

    # R3: stale provisioned_book.runtime_binding_id vs embedded runtime_binding.runtime_binding_id="rb-new"
    stale_book_conflict = {
        **book_record,
        "runtime_binding_id": binding_id,
        "runtime_binding": {**binding, "runtime_binding_id": "rb-new"},
    }
    rb_conflict_book = build_trader_paper_book_readback(
        store=_EmptyStore(),
        decision_lock_owner=_NoLockOwner(),
        tenant_id=tenant_id,
        user_id=user_id,
        broker_order_client=_StubBroker(),
        binding_telemetry_client=BindingTelemetryReadClient(get_read_store=lambda: _FlatRS()),
        paper_book_reader=lambda *_a, **_kw: stale_book_conflict,
        utc_now=lambda: snap,
    )["binding_telemetry"]
    assert rb_conflict_book["available"] is False
    assert rb_conflict_book["ledger_pnl_status"] == "unavailable"
    assert rb_conflict_book["ledger_pnl_unavailable_reason"] == "binding_mismatch"
    assert rb_conflict_book["realized_pnl"] is None and rb_conflict_book["pnl"] is None

    # R3: raw currency conflict, obs self-conflict, and future obs cutoff
    raw_curr_conflict = {**flat_raw, "currency": "USD", "pnl_currency": "TWD"}
    bt_rc = _readback(raw_curr_conflict)["binding_telemetry"]
    assert bt_rc["ledger_pnl_status"] == "unavailable"
    assert bt_rc["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
    assert bt_rc["realized_pnl"] is None and bt_rc["currency"] is None

    obs_self_conflict = {
        **flat_raw,
        "quarter_equity_observations": [
            {**flat_raw["quarter_equity_observations"][0], "currency": "TWD", "pnl_currency": "USD"}
        ],
    }
    bt_osc = _readback(obs_self_conflict)["binding_telemetry"]
    assert bt_osc["ledger_pnl_status"] == "unavailable"
    assert bt_osc["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
    assert bt_osc["realized_pnl"] is None and bt_osc["currency"] is None

    no_curr_obs = {
        k: v for k, v in flat_raw.items() if k not in ("_currency_by_symbol", "currency", "pnl_currency", "pnl_at", "pnl_as_of")
    }
    no_curr_obs["ledger_fill_count"] = 3
    no_curr_obs["quarter_equity_observations"] = [
        {k: v for k, v in flat_raw["quarter_equity_observations"][0].items() if k != "currency"},
        {**flat_raw["quarter_equity_observations"][0], "as_of": "2026-12-12T04:00:00Z", "currency": "TWD"},
    ]
    bt_fc = _readback(no_curr_obs)["binding_telemetry"]
    assert bt_fc["ledger_pnl_status"] == "unavailable"
    assert bt_fc["ledger_pnl_unavailable_reason"] == "no_currency_fact"
    assert bt_fc["realized_pnl"] is None and bt_fc["currency"] is None
