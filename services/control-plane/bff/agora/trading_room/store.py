"""Agora trading-room stores.

Provides simple dict-backed stores for TradingDecisionEvent and TradingIntent
records within a single BFF process.  Not durable — each restart starts empty.

Safety invariant: this module never persists broker orders, RuntimeBinding
mutations, or capital binding changes.  Every persisted decision, intent, and
handoff record has the canonical no_order_route_proof for its schema.
"""
from __future__ import annotations

import copy
import functools
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from .library_pg import (
    backfill_legacy_jsonb,
    count_user_receipts,
    get_receipt,
    run_migrations,
    save_receipt,
)
from .transaction import current_uow, postgres_transaction
from .library_store import (
    LibraryStoreMixin,
    build_library_preview_proposal_record,
    is_library_preview_record,
)


BACKEND_ENV = "AGORA_TRADING_ROOM_STORE_BACKEND"
DSN_ENV = "AGORA_TRADING_ROOM_STORE_DSN"
SCHEMA_ENV = "AGORA_TRADING_ROOM_STORE_SCHEMA"
DEFAULT_SCHEMA = "agora"
_logger = logging.getLogger(__name__)


class TradingRoomStore(LibraryStoreMixin):
    """Thread-unsafe single-process store for trading room decision events and intents."""

    def __init__(self) -> None:
        self._decision_events: Dict[str, Dict[str, Any]] = {}
        self._intents: Dict[str, Dict[str, Any]] = {}
        self._intent_states: Dict[str, str] = {}
        self._handoffs: Dict[str, Dict[str, Any]] = {}
        self._handoffs_by_intent: Dict[str, List[str]] = {}
        self._trader_decisions: Dict[str, List[Dict[str, Any]]] = {}
        self._idempotency_keys: Dict[str, bool] = {}
        self._workspace_proposals: Dict[str, Dict[str, Any]] = {}
        self._workspaces: Dict[str, Dict[str, Any]] = {}
        self._widget_revision_proposals: Dict[str, Dict[str, Any]] = {}
        self._workspace_versions: Dict[str, List[Dict[str, Any]]] = {}
        self._workspace_revision_decisions: Dict[str, List[Dict[str, Any]]] = {}
        self._init_library_state()

    # ------------------------------------------------------------------
    # Decision events
    # ------------------------------------------------------------------

    _REQUIRED_PROOF = "agora_decision_support_only"
    MAX_PENDING_REVIEW_EVENTS = 200

    def upsert_decision_event(self, event: Dict[str, Any]) -> Dict[str, Any]:
        proof = event.get("no_order_route_proof")
        if proof != self._REQUIRED_PROOF:
            raise ValueError(
                f"D1 safety invariant: no_order_route_proof must be "
                f"'{self._REQUIRED_PROOF}', got {proof!r}"
            )
        event_id = event["decision_event_id"]
        self._decision_events[event_id] = event
        return event

    def create_decision_event_if_absent(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """Atomically create the event; return the existing one untouched if present.

        On the Postgres backend this runs inside the single FOR UPDATE
        transaction, so concurrent identical creates cannot overwrite a
        decided event.
        """
        existing = self._decision_events.get(event["decision_event_id"])
        if existing is not None:
            return existing
        created = self.upsert_decision_event(event)
        # Bound the projection write path: keep at most
        # MAX_PENDING_REVIEW_EVENTS undecided events, evicting the oldest
        # pending_review ones (oldest triggered_at). Decided/terminal events
        # are never evicted.
        # Order by persisted triggered_at (tie-break on id): dict order is not
        # event age after a PostgreSQL JSONB reload.
        pending = sorted(
            (
                v for k, v in self._decision_events.items()
                if v.get("state") == "pending_review" and k != event["decision_event_id"]
            ),
            key=lambda v: (str(v.get("triggered_at", "")), str(v["decision_event_id"])),
        )
        overflow = len(pending) + 1 - self.MAX_PENDING_REVIEW_EVENTS
        for v in pending[: max(0, overflow)]:
            del self._decision_events[v["decision_event_id"]]
        return created

    def get_decision_event(self, decision_event_id: str) -> Optional[Dict[str, Any]]:
        return self._decision_events.get(decision_event_id)

    def list_decision_events(
        self,
        *,
        scope: Optional[Dict[str, str]] = None,
        strategy_id: Optional[str] = None,
        event_kind: Optional[str] = None,
        state: Optional[str] = None,
        page_size: int = 20,
        next_page_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        items = list(self._decision_events.values())
        if scope is not None:
            items = [e for e in items if all(e.get(k) == v for k, v in scope.items())]
        if strategy_id:
            items = [e for e in items if e.get("strategy_id") == strategy_id]
        if event_kind:
            items = [e for e in items if e.get("event_kind") == event_kind]
        if state:
            items = [e for e in items if e.get("state") == state]
        # Naive offset-based pagination keyed by decision_event_id lexicographic order
        items.sort(key=lambda e: e.get("triggered_at", ""))
        start = 0
        if next_page_token:
            ids = [e["decision_event_id"] for e in items]
            if next_page_token in ids:
                start = ids.index(next_page_token) + 1  # start AFTER the token item
        page = items[start : start + page_size]
        has_more = (start + page_size) < len(items)
        token = page[-1]["decision_event_id"] if has_more and page else None
        return {
            "items": page,
            "page_info": {
                "next_page_token": token,
                "page_size": len(page),
                "has_more": has_more,
            },
        }

    def record_trader_decision(
        self, decision_event_id: str, decision_record: Dict[str, Any],
        *, expected_event: Optional[Dict[str, Any]] = None,
        intent: Optional[Dict[str, Any]] = None,
    ) -> None:
        event = self._decision_events.get(decision_event_id)
        if expected_event is not None and event != expected_event:
            raise ValueError("decision_event_changed")
        if intent is not None:
            self.upsert_intent(intent, state="draft")
        self._trader_decisions.setdefault(decision_event_id, []).append(decision_record)
        if event is not None:
            action = decision_record.get("decision")
            state_map = {
                "approve": "decided",
                "reject": "decided",
                "defer": "decided",
                "modify": "decided",
            }
            if action in state_map:
                event["state"] = state_map[action]
                decision_state_map = {
                    "approve": "approved_by_trader",
                    "reject": "rejected_by_trader",
                    "defer": "deferred",
                    "modify": "approved_by_trader",
                }
                event["decision_state"] = decision_state_map[action]
                if intent is not None:
                    event["intent_ref"] = intent["intent_id"]

    # ------------------------------------------------------------------
    # Trading intents
    # ------------------------------------------------------------------

    _REQUIRED_INTENT_PROOF = "agora_intent_record_only"
    _REQUIRED_HANDOFF_PROOF = "agora_request_only_no_order_route"

    def upsert_intent(self, intent: Dict[str, Any], *, state: str = "draft") -> Dict[str, Any]:
        proof = intent.get("no_order_route_proof")
        if proof != self._REQUIRED_INTENT_PROOF:
            raise ValueError(
                f"D1 safety invariant: TradingIntent.no_order_route_proof must be "
                f"'{self._REQUIRED_INTENT_PROOF}', got {proof!r}"
            )
        intent_id = intent["intent_id"]
        self._intents[intent_id] = dict(intent)
        self._intent_states[intent_id] = state
        return self._intents[intent_id]

    def get_intent(self, intent_id: str) -> Optional[Dict[str, Any]]:
        return self._intents.get(intent_id)

    def get_intent_state(self, intent_id: str) -> Optional[str]:
        if intent_id not in self._intents:
            return None
        return self._intent_states.get(intent_id, "draft")

    def set_intent_state(self, intent_id: str, state: str) -> Optional[Dict[str, Any]]:
        if intent_id not in self._intents:
            return None
        self._intent_states[intent_id] = state
        return self._intents[intent_id]

    # ------------------------------------------------------------------
    # Governed intent handoffs
    # ------------------------------------------------------------------

    def upsert_handoff(self, handoff: Dict[str, Any]) -> Dict[str, Any]:
        proof = handoff.get("no_order_route_proof")
        if proof != self._REQUIRED_HANDOFF_PROOF:
            raise ValueError(
                f"D1 safety invariant: GovernedIntentHandoff.no_order_route_proof must be "
                f"'{self._REQUIRED_HANDOFF_PROOF}', got {proof!r}"
            )
        intent_id = handoff["intent_id"]
        if intent_id not in self._intents:
            raise KeyError(intent_id)
        handoff_id = handoff["handoff_id"]
        if handoff_id in self._handoffs:
            raise ValueError(f"Duplicate handoff_id: {handoff_id}")
        self._handoffs[handoff_id] = dict(handoff)
        self._handoffs_by_intent.setdefault(intent_id, []).append(handoff_id)
        if handoff.get("state") == "submitted":
            self._intent_states[intent_id] = "submitted"
        return self._handoffs[handoff_id]

    def get_handoff(self, handoff_id: str) -> Optional[Dict[str, Any]]:
        return self._handoffs.get(handoff_id)

    def list_handoffs_for_intent(self, intent_id: str) -> List[Dict[str, Any]]:
        return [
            self._handoffs[handoff_id]
            for handoff_id in self._handoffs_by_intent.get(intent_id, [])
            if handoff_id in self._handoffs
        ]

    # Paper execution handoffs (AGORA-PAPER-INTENT-EXECUTION-20261127). The
    # reader is the paper execution lane (paper-signal-producer); it writes the
    # handoff state back here. Agora itself never routes an order.
    PAPER_EXECUTION_QUEUE = "paper_execution"
    PAPER_EXECUTION_OPEN_STATES = ("submitted", "accepted", "partially_filled")
    _PAPER_EXECUTION_TRANSITIONS = {
        "submitted": {"accepted", "rejected"},
        "accepted": {"filled", "partially_filled", "rejected"},
        "partially_filled": {"filled"},
    }

    def list_paper_execution_handoffs(
        self, *, tenant_id: str, limit: int = 100
    ) -> List[Dict[str, Any]]:
        """Open paper_execution handoffs of one tenant, oldest first, bounded."""
        items = []
        for handoff in self._handoffs.values():
            if handoff.get("target_queue") != self.PAPER_EXECUTION_QUEUE:
                continue
            if handoff.get("state") not in self.PAPER_EXECUTION_OPEN_STATES:
                continue
            owner = (handoff.get("paper_execution") or {}).get("owner") or {}
            if str(owner.get("tenant_id") or "") != str(tenant_id):
                continue
            items.append(handoff)
        items.sort(key=lambda h: (str(h.get("created_at") or ""), str(h.get("handoff_id"))))
        return [dict(h) for h in items[: max(1, int(limit))]]

    def apply_paper_execution_state(
        self,
        handoff_id: str,
        *,
        tenant_id: str,
        state: str,
        result: Dict[str, Any],
        updated_at: str,
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Write the paper execution owner's state back to one handoff.

        Returns ``(handoff, changed)``. A replay of the current state with the
        same result is idempotent (``changed`` False). Raises ``ValueError``
        with ``paper_execution_transition_invalid`` for any other transition.
        """
        handoff = self._handoffs.get(handoff_id)
        if handoff is None or handoff.get("target_queue") != self.PAPER_EXECUTION_QUEUE:
            return None, False
        block = dict(handoff.get("paper_execution") or {})
        owner = block.get("owner") or {}
        if str(owner.get("tenant_id") or "") != str(tenant_id):
            return None, False
        current = str(handoff.get("state") or "")
        if current == state:
            if (block.get("result") or {}) == result:
                return dict(handoff), False
            if state != "partially_filled":
                raise ValueError("paper_execution_transition_invalid")
        elif state not in self._PAPER_EXECUTION_TRANSITIONS.get(current, set()):
            raise ValueError("paper_execution_transition_invalid")
        history = list(block.get("state_history") or [])
        history.append({"state": state, "at": updated_at, "reason_code": result.get("reason_code")})
        block["result"] = dict(result)
        block["state_history"] = history[-10:]
        handoff["paper_execution"] = block
        handoff["state"] = state
        handoff["updated_at"] = updated_at
        intent_id = handoff.get("intent_id")
        if intent_id in self._intents:
            self._intent_states[intent_id] = state
        return dict(handoff), True

    def list_trader_paper_book_records(
        self,
        *,
        tenant_id: str,
        user_id: str,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Owner-scoped snapshot of one trader's intents and paper_execution handoffs."""
        clean_tenant = str(tenant_id or "").strip()
        clean_user = str(user_id or "").strip()
        owned_intents: List[Dict[str, Any]] = []
        owned_intent_ids: set[str] = set()
        for intent_id, intent in self._intents.items():
            meta = intent.get("metadata") if isinstance(intent.get("metadata"), dict) else {}
            it_tenant = str(intent.get("tenant_id") or meta.get("tenant_id") or "").strip()
            it_user = str(
                meta.get("user_id")
                or meta.get("agora_user_id")
                or intent.get("user_id")
                or intent.get("operator_id")
                or ""
            ).strip()
            if it_tenant and it_tenant != clean_tenant:
                continue
            if it_user != clean_user:
                continue
            intent_copy = copy.deepcopy(intent)
            intent_copy.setdefault("lifecycle_state", self._intent_states.get(intent_id, "draft"))
            owned_intents.append(intent_copy)
            owned_intent_ids.add(str(intent_id))

        owned_handoffs: List[Dict[str, Any]] = []
        for handoff in self._handoffs.values():
            pe = handoff.get("paper_execution") if isinstance(handoff.get("paper_execution"), dict) else {}
            owner = pe.get("owner") if isinstance(pe.get("owner"), dict) else {}
            hof_tenant = str(handoff.get("tenant_id") or owner.get("tenant_id") or "").strip()
            hof_user = str(owner.get("user_id") or owner.get("agora_user_id") or "").strip()
            if hof_tenant and hof_tenant != clean_tenant:
                continue
            is_owner = bool(hof_user and hof_user == clean_user)
            if not is_owner:
                req_by = handoff.get("requested_by") if isinstance(handoff.get("requested_by"), dict) else {}
                actor_ref = str(req_by.get("actor_ref") or "").strip()
                if actor_ref and actor_ref == clean_user and (not hof_tenant or hof_tenant == clean_tenant):
                    is_owner = True
            if not is_owner and str(handoff.get("intent_id") or "") in owned_intent_ids:
                is_owner = True
            if is_owner:
                owned_handoffs.append(copy.deepcopy(handoff))

        owned_intents.sort(
            key=lambda it: (str(it.get("expressed_at") or ""), str(it.get("intent_id") or ""))
        )
        owned_handoffs.sort(
            key=lambda h: (str(h.get("created_at") or ""), str(h.get("handoff_id") or ""))
        )
        return {
            "intents": owned_intents,
            "handoffs": owned_handoffs,
        }

    def reconcile_paper_execution_fill(
        self,
        handoff_id: str,
        *,
        tenant_id: str,
        state: str,
        result: Dict[str, Any],
        updated_at: str,
    ) -> Optional[Dict[str, Any]]:
        """Reconcile a paper_execution handoff when readback observes a fill or update."""
        handoff = self._handoffs.get(handoff_id)
        if handoff is None or handoff.get("target_queue") != self.PAPER_EXECUTION_QUEUE:
            return None
        block = dict(handoff.get("paper_execution") or {})
        owner = block.get("owner") or {}
        if str(owner.get("tenant_id") or "") != str(tenant_id):
            return None
        current = str(handoff.get("state") or "")
        if current in {"rejected", "cancelled", "expired"}:
            return dict(handoff)
        merged_result = dict(block.get("result") or {})
        for k, v in result.items():
            if v is not None:
                merged_result[k] = v
        merged_result.setdefault("environment", "paper")
        merged_result.setdefault("no_order_route_proof", self._REQUIRED_HANDOFF_PROOF)
        merged_result.setdefault("updated_by", "paper-book-readback")
        history = list(block.get("state_history") or [])
        if current != state:
            if current == "submitted" and state in {"filled", "partially_filled"}:
                history.append({"state": "accepted", "at": updated_at, "reason_code": None})
            history.append({"state": state, "at": updated_at, "reason_code": merged_result.get("reason_code")})
        block["result"] = merged_result
        block["state_history"] = history[-10:]
        handoff["paper_execution"] = block
        handoff["state"] = state
        handoff["updated_at"] = updated_at
        intent_id = handoff.get("intent_id")
        if intent_id in self._intents:
            self._intent_states[intent_id] = state
        return copy.deepcopy(handoff)

    def withdraw_intent(self, intent_id: str, *, withdrawn_at: str) -> Optional[Dict[str, Any]]:
        intent = self.set_intent_state(intent_id, "withdrawn")
        if intent is None:
            return None

        withdrawn_handoff_ids: List[str] = []
        for handoff in self.list_handoffs_for_intent(intent_id):
            if handoff.get("state") in {"draft", "submitted"}:
                handoff["state"] = "withdrawn"
                handoff["updated_at"] = withdrawn_at
                withdrawn_handoff_ids.append(handoff["handoff_id"])

        return {
            "intent": intent,
            "state": "withdrawn",
            "withdrawn_handoff_ids": withdrawn_handoff_ids,
        }

    # ------------------------------------------------------------------
    # Idempotency
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Trading Room workspace proposals and workspaces
    # ------------------------------------------------------------------

    def upsert_workspace_proposal(
        self,
        proposal: Dict[str, Any],
        *,
        tenant_id: str,
        user_id: str,
        generation_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        proposal_id = str(proposal["proposalId"])
        existing = self._workspace_proposals.get(proposal_id) or {}
        if generation_meta is None:
            generation_meta = existing.get("generation_meta") or {}
        strategy_id = str(proposal.get("strategyId") or "")
        workspace_id = str((generation_meta or {}).get("workspaceId") or "")
        if not workspace_id and strategy_id:
            ws = self.get_workspace_for_strategy(
                strategy_id, tenant_id=tenant_id, user_id=user_id
            )
            if ws is not None:
                workspace_id = str(ws.get("id") or "")
                generation_meta = {**generation_meta, "workspaceId": workspace_id}
        if proposal.get("status") == "preview":
            self.supersede_pending_proposals_for_workspace(
                tenant_id=tenant_id,
                user_id=user_id,
                workspace_id=workspace_id or None,
                strategy_id=strategy_id or None,
                keep_proposal_id=proposal_id,
                superseded_at=str(proposal.get("generatedAt") or ""),
            )
        self._workspace_proposals[proposal_id] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "proposal": copy.deepcopy(proposal),
            "generation_meta": copy.deepcopy(generation_meta),
        }
        return copy.deepcopy(proposal)

    def get_workspace_proposal_record(self, proposal_id: str) -> Optional[Dict[str, Any]]:
        record = self._workspace_proposals.get(proposal_id)
        return copy.deepcopy(record) if record is not None else None

    def get_workspace_proposal_generation_meta(self, proposal_id: str) -> Dict[str, Any]:
        record = self._workspace_proposals.get(proposal_id) or {}
        return copy.deepcopy(record.get("generation_meta") or {})

    def upsert_workspace(
        self,
        workspace: Dict[str, Any],
        *,
        tenant_id: str,
        user_id: str,
    ) -> Dict[str, Any]:
        workspace_id = str(workspace["id"])
        self._workspaces[workspace_id] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "workspace": copy.deepcopy(workspace),
        }
        return copy.deepcopy(workspace)

    def get_workspace_record(self, workspace_id: str) -> Optional[Dict[str, Any]]:
        record = self._workspaces.get(workspace_id)
        return copy.deepcopy(record) if record is not None else None

    def get_workspace_for_strategy(
        self,
        strategy_id: str,
        strategy_version: Optional[str] = None,
        *,
        tenant_id: str,
        user_id: str,
    ) -> Optional[Dict[str, Any]]:
        matching = self.list_workspaces(
            tenant_id=tenant_id,
            user_id=user_id,
            strategy_id=strategy_id,
            strategy_version=strategy_version,
        )
        return matching[0] if matching else None

    def list_workspaces(
        self,
        *,
        tenant_id: str,
        user_id: str,
        strategy_id: Optional[str] = None,
        strategy_version: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        for record in self._workspaces.values():
            if str(record.get("tenant_id") or "") != tenant_id or str(record.get("user_id") or "") != user_id:
                continue
            ws = record.get("workspace") or {}
            ws_strategy_id = str(ws.get("strategyId") or ws.get("strategy_id") or "")
            if strategy_id and ws_strategy_id != strategy_id:
                continue
            ws_strategy_version = str(ws.get("strategyVersion") or ws.get("strategy_version") or "")
            if strategy_version and ws_strategy_version != strategy_version:
                continue
            results.append(copy.deepcopy(ws))
        results.sort(key=lambda item: str(item.get("updatedAt") or item.get("createdAt") or ""), reverse=True)
        return results

    # ------------------------------------------------------------------
    # Widget revision proposals
    # ------------------------------------------------------------------

    def upsert_widget_revision_proposal(
        self,
        proposal: Dict[str, Any],
        *,
        tenant_id: str,
        user_id: str,
        trigger_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        proposal_id = str(proposal["id"])
        existing = self._widget_revision_proposals.get(proposal_id) or {}
        if trigger_meta is None:
            trigger_meta = existing.get("trigger_meta") or {}
        workspace_id = str(proposal.get("workspaceId") or "")
        strategy_id = str((trigger_meta or {}).get("strategyId") or "")
        if not strategy_id and workspace_id:
            ws_rec = self._workspaces.get(workspace_id) or {}
            ws_obj = ws_rec.get("workspace") or {}
            strategy_id = str(ws_obj.get("strategyId") or "")
        if proposal.get("status") == "preview":
            self.supersede_pending_proposals_for_workspace(
                tenant_id=tenant_id,
                user_id=user_id,
                workspace_id=workspace_id or None,
                strategy_id=strategy_id or None,
                keep_proposal_id=proposal_id,
                superseded_at=str((trigger_meta or {}).get("createdAt") or ""),
            )
        self._widget_revision_proposals[proposal_id] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "proposal": copy.deepcopy(proposal),
            "trigger_meta": copy.deepcopy(trigger_meta),
        }
        return copy.deepcopy(proposal)

    def get_widget_revision_proposal_record(
        self,
        proposal_id: str,
    ) -> Optional[Dict[str, Any]]:
        record = self._widget_revision_proposals.get(proposal_id)
        return copy.deepcopy(record) if record is not None else None

    def supersede_pending_proposals_for_workspace(
        self,
        *,
        tenant_id: str,
        user_id: str,
        workspace_id: Optional[str] = None,
        strategy_id: Optional[str] = None,
        keep_proposal_id: Optional[str] = None,
        superseded_at: Optional[str] = None,
    ) -> List[str]:
        """Enforce SD §9.2: at most one pending ('preview') proposal per workspace.

        A newer trigger or proposal replaces the existing pending one by marking
        it ``superseded``.
        """
        target_workspace_ids: set[str] = set()
        if workspace_id:
            target_workspace_ids.add(str(workspace_id))
        target_strategy_id = str(strategy_id or "").strip()
        if workspace_id and not target_strategy_id:
            ws_rec = self._workspaces.get(str(workspace_id))
            if ws_rec and str(ws_rec.get("tenant_id")) == tenant_id and str(ws_rec.get("user_id")) == user_id:
                target_strategy_id = str((ws_rec.get("workspace") or {}).get("strategyId") or "").strip()
        if target_strategy_id:
            for ws in self.list_workspaces(
                tenant_id=tenant_id, user_id=user_id, strategy_id=target_strategy_id
            ):
                if ws.get("id"):
                    target_workspace_ids.add(str(ws["id"]))

        superseded_ids: List[str] = []
        for pid, rec in self._widget_revision_proposals.items():
            if str(rec.get("tenant_id") or "") != tenant_id or str(rec.get("user_id") or "") != user_id:
                continue
            prop = rec.get("proposal") or {}
            if pid == keep_proposal_id or prop.get("status") != "preview":
                continue
            prop_ws_id = str(prop.get("workspaceId") or "")
            if prop_ws_id and prop_ws_id in target_workspace_ids:
                prop["status"] = "superseded"
                tmeta = rec.setdefault("trigger_meta", {})
                if superseded_at:
                    tmeta["supersededAt"] = superseded_at
                if keep_proposal_id:
                    tmeta["supersededBy"] = keep_proposal_id
                superseded_ids.append(pid)

        for pid, rec in self._workspace_proposals.items():
            if str(rec.get("tenant_id") or "") != tenant_id or str(rec.get("user_id") or "") != user_id:
                continue
            prop = rec.get("proposal") or {}
            if is_library_preview_record(rec):
                continue  # install previews expire/apply on their own lifecycle; the Workspace ETag guards them
            if pid == keep_proposal_id or prop.get("status") != "preview":
                continue
            gmeta = rec.setdefault("generation_meta", {})
            rec_ws_id = str(gmeta.get("workspaceId") or "")
            rec_strat_id = str(prop.get("strategyId") or "")
            matches_ws = bool(rec_ws_id and rec_ws_id in target_workspace_ids)
            matches_strat = bool(target_strategy_id and rec_strat_id == target_strategy_id)
            if matches_ws or matches_strat:
                prop["status"] = "superseded"
                if superseded_at:
                    gmeta["supersededAt"] = superseded_at
                if keep_proposal_id:
                    gmeta["supersededBy"] = keep_proposal_id
                superseded_ids.append(pid)

        return superseded_ids

    def record_workspace_revision_decision(
        self,
        workspace_id: str,
        entry: Dict[str, Any],
        *,
        tenant_id: str,
        user_id: str,
    ) -> Dict[str, Any]:
        """Record a V11 §10.3 change-log entry for an accepted or rejected proposal."""
        key = f"{tenant_id}:{user_id}:{workspace_id}"
        record = copy.deepcopy(entry)
        self._workspace_revision_decisions.setdefault(key, []).append(record)
        return copy.deepcopy(record)

    def list_workspace_revision_decisions(
        self,
        workspace_id: str,
        *,
        tenant_id: str,
        user_id: str,
    ) -> List[Dict[str, Any]]:
        key = f"{tenant_id}:{user_id}:{workspace_id}"
        return copy.deepcopy(self._workspace_revision_decisions.get(key, []))

    def list_workspace_revision_proposals(
        self,
        *,
        tenant_id: str,
        user_id: str,
        workspace_id: Optional[str] = None,
        strategy_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List workspace and widget revision proposals for one trader's workspace."""
        target_workspace_ids: set[str] = set()
        if workspace_id:
            target_workspace_ids.add(str(workspace_id))
        resolved_strategy_id = str(strategy_id or "").strip()
        if workspace_id and not resolved_strategy_id:
            ws_rec = self._workspaces.get(str(workspace_id))
            if ws_rec and str(ws_rec.get("tenant_id")) == tenant_id and str(ws_rec.get("user_id")) == user_id:
                resolved_strategy_id = str((ws_rec.get("workspace") or {}).get("strategyId") or "").strip()
        if resolved_strategy_id:
            for ws in self.list_workspaces(
                tenant_id=tenant_id, user_id=user_id, strategy_id=resolved_strategy_id
            ):
                if ws.get("id"):
                    target_workspace_ids.add(str(ws["id"]))

        items: List[Dict[str, Any]] = []
        for pid, rec in self._workspace_proposals.items():
            if str(rec.get("tenant_id") or "") != tenant_id or str(rec.get("user_id") or "") != user_id:
                continue
            if is_library_preview_record(rec):
                continue  # Library install previews are not Trading Room revision proposals
            prop = copy.deepcopy(rec.get("proposal") or {})
            gmeta = copy.deepcopy(rec.get("generation_meta") or {})
            rec_ws_id = str(gmeta.get("workspaceId") or "")
            rec_strat_id = str(prop.get("strategyId") or "")
            if target_workspace_ids or resolved_strategy_id:
                if not (
                    (rec_ws_id and rec_ws_id in target_workspace_ids)
                    or (resolved_strategy_id and rec_strat_id == resolved_strategy_id)
                ):
                    continue
            eff_ws_id = rec_ws_id or (next(iter(target_workspace_ids)) if len(target_workspace_ids) == 1 else None)
            items.append({
                "id": pid,
                "proposal_id": pid,
                "proposalId": pid,
                "proposal_kind": "workspace_proposal",
                "proposalKind": "workspace_proposal",
                "workspace_id": eff_ws_id,
                "workspaceId": eff_ws_id,
                "strategy_id": rec_strat_id,
                "strategyId": rec_strat_id,
                "strategy_version": prop.get("strategyVersion"),
                "strategyVersion": prop.get("strategyVersion"),
                "view_id": None,
                "viewId": None,
                "widget_id": None,
                "widgetId": None,
                "trigger": str(gmeta.get("trigger") or "strategy_version_selected"),
                "proposer": str(gmeta.get("proposer") or "trading_servant"),
                "change_summary": str(gmeta.get("changeSummary") or prop.get("rationale") or ""),
                "changeSummary": str(gmeta.get("changeSummary") or prop.get("rationale") or ""),
                "rationale": str(prop.get("rationale") or ""),
                "status": str(prop.get("status") or "preview"),
                "created_at": str(prop.get("generatedAt") or ""),
                "createdAt": str(prop.get("generatedAt") or ""),
                "habit_refs": list(gmeta.get("habitRefs") or []),
                "habitRefs": list(gmeta.get("habitRefs") or []),
                "trigger_details": gmeta.get("triggerDetails") or {},
                "triggerDetails": gmeta.get("triggerDetails") or {},
                "superseded_by": gmeta.get("supersededBy"),
                "supersededBy": gmeta.get("supersededBy"),
                "proposal": prop,
            })

        for pid, rec in self._widget_revision_proposals.items():
            if str(rec.get("tenant_id") or "") != tenant_id or str(rec.get("user_id") or "") != user_id:
                continue
            prop = copy.deepcopy(rec.get("proposal") or {})
            tmeta = copy.deepcopy(rec.get("trigger_meta") or {})
            prop_ws_id = str(prop.get("workspaceId") or "")
            if target_workspace_ids and prop_ws_id not in target_workspace_ids:
                continue
            items.append({
                "id": pid,
                "proposal_id": pid,
                "proposalId": pid,
                "proposal_kind": "widget_revision_proposal",
                "proposalKind": "widget_revision_proposal",
                "workspace_id": prop_ws_id,
                "workspaceId": prop_ws_id,
                "strategy_id": str(tmeta.get("strategyId") or resolved_strategy_id or ""),
                "strategyId": str(tmeta.get("strategyId") or resolved_strategy_id or ""),
                "strategy_version": tmeta.get("strategyVersion"),
                "strategyVersion": tmeta.get("strategyVersion"),
                "view_id": prop.get("viewId"),
                "viewId": prop.get("viewId"),
                "widget_id": prop.get("widgetId"),
                "widgetId": prop.get("widgetId"),
                "trigger": str(tmeta.get("trigger") or "manual_or_servant_widget_revision"),
                "proposer": str(tmeta.get("proposer") or "trading_servant"),
                "change_summary": str(tmeta.get("changeSummary") or prop.get("instruction") or ""),
                "changeSummary": str(tmeta.get("changeSummary") or prop.get("instruction") or ""),
                "rationale": str(prop.get("rationale") or ""),
                "status": str(prop.get("status") or "preview"),
                "created_at": str(tmeta.get("createdAt") or ""),
                "createdAt": str(tmeta.get("createdAt") or ""),
                "habit_refs": list(tmeta.get("habitRefs") or []),
                "habitRefs": list(tmeta.get("habitRefs") or []),
                "trigger_details": tmeta.get("triggerDetails") or {},
                "triggerDetails": tmeta.get("triggerDetails") or {},
                "superseded_by": tmeta.get("supersededBy"),
                "supersededBy": tmeta.get("supersededBy"),
                "proposal": prop,
            })

        items.sort(key=lambda it: (str(it.get("created_at") or ""), str(it.get("proposal_id") or "")), reverse=True)
        pending = [it for it in items if it.get("status") == "preview"]
        primary_ws = workspace_id or (next(iter(target_workspace_ids)) if len(target_workspace_ids) == 1 else "")
        decisions: List[Dict[str, Any]] = []
        for ws_key in dict.fromkeys([k for k in (primary_ws, resolved_strategy_id) if k]):
            decisions.extend(
                self.list_workspace_revision_decisions(
                    ws_key, tenant_id=tenant_id, user_id=user_id
                )
            )
        widget_props = [it["proposal"] for it in items if it.get("proposal_kind") == "widget_revision_proposal"]
        ws_props = [it["proposal"] for it in items if it.get("proposal_kind") == "workspace_proposal"]
        return {
            "workspace_id": primary_ws or None,
            "workspaceId": primary_ws or None,
            "strategy_id": resolved_strategy_id or None,
            "strategyId": resolved_strategy_id or None,
            "pending_proposal": pending[0] if pending else None,
            "pendingProposal": pending[0] if pending else None,
            "pending_count": len(pending),
            "pendingCount": len(pending),
            "max_pending_per_workspace": 1,
            "direct_servant_edit_allowed": False,
            "proposals": items,
            "widget_revision_proposals": widget_props,
            "workspace_proposals": ws_props,
            "change_log": decisions,
            "changeLog": decisions,
        }

    # ------------------------------------------------------------------
    # Workspace versions and change log
    # ------------------------------------------------------------------

    # Cap retained version snapshots per workspace (desk and strategy) so
    # repeated layout/revision mutations cannot grow trading_room_store_state
    # without bound. Oldest snapshots are pruned synchronously on write.
    MAX_WORKSPACE_VERSIONS = 50

    def record_workspace_version(
        self,
        workspace: Dict[str, Any],
        *,
        tenant_id: str,
        user_id: str,
        created_at: str,
        change_summary: str,
        generated_by: Optional[str] = None,
        changed_by: Optional[str] = None,
        reason: Optional[str] = None,
        affected_views: Optional[List[str]] = None,
        affected_widgets: Optional[List[str]] = None,
        effect_evaluation: Optional[str] = None,
        source_revision_proposal_id: Optional[str] = None,
        rollback_of_version_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        workspace_id = str(workspace["id"])
        versions = self._workspace_versions.setdefault(workspace_id, [])
        dashboard_version = int(workspace.get("dashboardVersion") or 0)
        for version in versions:
            if int(version.get("dashboardVersion") or 0) == dashboard_version:
                return copy.deepcopy(version)

        previous_version_id = versions[-1]["id"] if versions else None
        version_id = f"trdv_{workspace_id}_v{dashboard_version}"
        record = {
            "id": version_id,
            "userId": workspace["userId"],
            "strategyId": workspace["strategyId"],
            "strategyVersion": workspace["strategyVersion"],
            "dashboardVersion": dashboard_version,
            "generatedBy": generated_by or workspace.get("generatedBy") or "user_modified",
            "previousVersionId": previous_version_id,
            "changeSummary": change_summary,
            "views": copy.deepcopy(workspace.get("views") or []),
            "createdAt": created_at,
            "status": "active",
            "changeLog": {
                "changedAt": created_at,
                "changedBy": changed_by or generated_by or workspace.get("generatedBy") or "user_modified",
                "reason": reason or change_summary,
                "affectedViews": list(affected_views or []),
                "affectedWidgets": list(affected_widgets or []),
                "effectEvaluation": effect_evaluation or "not_evaluated",
                "rollbackAvailable": True,
                "sourceRevisionProposalId": source_revision_proposal_id,
                "rollbackOfVersionId": rollback_of_version_id,
            },
        }
        for prior in versions:
            if prior.get("status") == "active":
                prior["status"] = "superseded"
                prior.setdefault("changeLog", {})["rollbackAvailable"] = True
        versions.append(record)
        if len(versions) > self.MAX_WORKSPACE_VERSIONS:
            del versions[: len(versions) - self.MAX_WORKSPACE_VERSIONS]
        return copy.deepcopy(record)

    def list_workspace_version_records(
        self,
        workspace_id: str,
        *,
        tenant_id: str,
        user_id: str,
    ) -> List[Dict[str, Any]]:
        workspace_record = self._workspaces.get(workspace_id)
        if (
            workspace_record is None
            or str(workspace_record.get("tenant_id") or "") != tenant_id
            or str(workspace_record.get("user_id") or "") != user_id
        ):
            return []
        return copy.deepcopy(self._workspace_versions.get(workspace_id, []))

    def get_workspace_version_record(
        self,
        workspace_id: str,
        version_id: str,
        *,
        tenant_id: str,
        user_id: str,
    ) -> Optional[Dict[str, Any]]:
        for version in self.list_workspace_version_records(
            workspace_id,
            tenant_id=tenant_id,
            user_id=user_id,
        ):
            if str(version.get("id") or "") == version_id:
                return version
        return None


class PostgresTradingRoomStore(TradingRoomStore):
    """Durable trading-room Workspace store + single-key SQL idempotency receipt access.

    Workspace / intent / decision / proposal state lives in one transaction-locked JSONB row
    (``trading-room-v1``, legacy Workspace adapter).  All Library domain tables are owned directly by
    :class:`PostgresLibraryRepository` in the normalized ``agora.library_*`` tables created by
    ``migrations/001_agora_library_and_idempotency.sql`` (SD_FREEZE_LIBRARY_PERSISTENCE v2.3 §2.2),
    and shared Workspace/Library receipts use single-key SQL in ``library_pg.py`` — no whole-tenant
    ``_lib_*`` dict codec remains.
    """

    _STATE_ID = "trading-room-v1"
    _STATE_ATTRS = (
        "_decision_events", "_intents", "_intent_states", "_handoffs",
        "_handoffs_by_intent", "_trader_decisions", "_idempotency_keys",
        "_workspace_proposals", "_workspaces", "_widget_revision_proposals",
        "_workspace_versions", "_workspace_revision_decisions",
    )
    # Retired runtime authority: the single library-v1 JSONB cell. Rows are only read by the one-time backfill
    # and then renamed to ``library-v1.retired`` (kept as the backup/rollback source).
    _LEGACY_LIBRARY_STATE_ID = "library-v1"
    _RETIRED_LIBRARY_STATE_ID = "library-v1.retired"
    # The 64 GiB business cap is physically reachable in the normalized tables: no artificial ceiling.
    LIBRARY_PHYSICAL_CEILING_BYTES = None

    def __init__(self, *, dsn: str, schema: str = DEFAULT_SCHEMA) -> None:
        if not dsn:
            raise ValueError("Postgres DSN is required for PostgresTradingRoomStore")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema):
            raise ValueError(f"Invalid Postgres schema name: {schema!r}")
        super().__init__()
        self.dsn = dsn
        self.schema = schema
        self._table = f'"{schema}"."trading_room_store_state"'
        self._bootstrap()

    def _connect(self) -> Any:
        try:
            import psycopg  # type: ignore[import]
        except ImportError as exc:
            raise RuntimeError("psycopg is required for PostgresTradingRoomStore") from exc
        return psycopg.connect(self.dsn)

    def _bootstrap(self) -> None:
        with self._connect() as conn:
            try:
                conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            except Exception as exc:
                if getattr(exc, "sqlstate", "") != "42501":
                    raise
                conn.rollback()
                row = conn.execute(
                    "SELECT 1 FROM information_schema.schemata WHERE schema_name = %s",
                    (self.schema,),
                ).fetchone()
                if not row:
                    raise
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    state_id TEXT PRIMARY KEY,
                    payload JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            conn.execute(
                f"INSERT INTO {self._table} (state_id) VALUES (%s) ON CONFLICT (state_id) DO NOTHING",
                (self._STATE_ID,),
            )
            run_migrations(conn, self.schema)
            self._backfill_legacy(conn)

    def _new_working_store(self) -> "TradingRoomStore":
        """A fresh, private in-memory working copy for ONE Workspace call/transaction."""
        work = TradingRoomStore()
        work._db_transaction_scoped = True  # rollback is the DB transaction's job, not a snapshot's
        return work

    def _load_into(self, work: "TradingRoomStore", payload: Any) -> None:
        payload = _json_payload(payload)
        for attr in self._STATE_ATTRS:
            setattr(work, attr, copy.deepcopy(payload.get(attr, {})))

    def _payload_of(self, work: "TradingRoomStore") -> Dict[str, Any]:
        return {attr: copy.deepcopy(getattr(work, attr)) for attr in self._STATE_ATTRS}

    def transaction(self) -> Any:
        """Request-scoped unit of work: every store/repo call inside shares one connection and one COMMIT."""
        return postgres_transaction(self._connect)

    def lock_idempotency(
        self, tenant_id: str, user_id: str, operation_id: str, resource_scope_id: str, idempotency_key: str
    ) -> None:
        uow = current_uow()
        if uow is not None:
            uow.lock_idempotency(tenant_id, user_id, operation_id, resource_scope_id, idempotency_key)

    def _with_conn(self, fn: Any) -> Any:
        uow = current_uow()
        if uow is not None:
            return fn(uow.connection)
        with self._connect() as conn:
            return fn(conn)

    # ---- single-key SQL idempotency receipts ----

    def idempotency_replay(
        self, tenant_id: str, user_id: str, ctx: Any, now: str
    ) -> Any:
        return self._with_conn(lambda conn: get_receipt(conn, self.schema, tenant_id, user_id, ctx, now))

    def record_idempotency_receipt(
        self, tenant_id: str, user_id: str, ctx: Any, *, status: int,
        etag: Optional[str], body: Dict[str, Any], ref: Dict[str, Any], now: str,
    ) -> None:
        self._with_conn(
            lambda conn: save_receipt(
                conn, self.schema, tenant_id, user_id, ctx, status=status, etag=etag, body=body, now=now
            )
        )

    def _library_repo(self) -> Any:
        from .library_repository import PostgresLibraryRepository

        return PostgresLibraryRepository(self.schema, connect=self._connect)

    def lock_receipt_quota(self, tenant_id: str, user_id: str, *, now: str) -> None:
        self._library_repo().lock_quota_rows(tenant_id, user_id, now=now)

    def admit_receipt_quota(
        self, tenant_id: str, user_id: str, body: Dict[str, Any], *, now: str
    ) -> None:
        repo = self._library_repo()
        add_bytes, writes_new_payload = repo.receipt_storage_plan(tenant_id, user_id, body, now=now)
        if writes_new_payload:
            repo.admit_mutation(tenant_id, user_id, now=now, payload_write=True, metadata_bytes=0)
        repo.admit_payload_bytes(tenant_id, user_id, add_bytes, now=now)

    def idempotency_receipt_count(self, tenant_id: str, user_id: str) -> int:
        return self._with_conn(lambda conn: count_user_receipts(conn, self.schema, tenant_id, user_id))

    def commit_workspace_mutation(self, **kwargs: Any) -> Any:
        """Advisory key lock -> single-key replay -> quota lock -> Workspace CAS/commit -> quota admit -> receipt."""
        idempotency = kwargs.get("idempotency")
        tenant_id = kwargs["tenant_id"]
        user_id = kwargs["user_id"]
        now = kwargs["now"]
        with self.transaction():
            if idempotency is not None:
                self.lock_idempotency(
                    tenant_id, user_id, idempotency.operation_id,
                    idempotency.resource_scope_id, idempotency.idempotency_key,
                )
                replay = self.idempotency_replay(tenant_id, user_id, idempotency, now)
                if replay is not None:
                    return replay
                self.lock_receipt_quota(tenant_id, user_id, now=now)
            result = self._call("commit_workspace_mutation", write=True, **{**kwargs, "idempotency": None})
            if idempotency is not None:
                ws = result.workspace or kwargs["workspace"]
                ver = result.version or {}
                self.admit_receipt_quota(tenant_id, user_id, result.response_body, now=now)
                self.record_idempotency_receipt(
                    tenant_id, user_id, idempotency,
                    status=result.status_code, etag=result.etag, body=result.response_body,
                    ref={"workspaceId": ws["id"], "versionId": ver.get("id")}, now=now,
                )
            return result

    def commit_library_workspace_operation(self, **kwargs: Any) -> Any:
        """Workspace-side CAS/version/decision/preview commit joining the ambient UoW (no _lib_* hydration)."""
        idempotency = kwargs.get("idempotency")
        tenant_id = kwargs["tenant_id"]
        user_id = kwargs["user_id"]
        now = kwargs["now"]
        with self.transaction():
            if idempotency is not None:
                self.lock_idempotency(
                    tenant_id, user_id, idempotency.operation_id,
                    idempotency.resource_scope_id, idempotency.idempotency_key,
                )
                replay = self.idempotency_replay(tenant_id, user_id, idempotency, now)
                if replay is not None:
                    return replay
                self.lock_receipt_quota(tenant_id, user_id, now=now)
            result = self._call("commit_library_workspace_operation", write=True, **{**kwargs, "idempotency": None})
            if idempotency is not None:
                ws = result.workspace or {}
                self.admit_receipt_quota(tenant_id, user_id, result.response_body, now=now)
                self.record_idempotency_receipt(
                    tenant_id, user_id, idempotency,
                    status=result.status_code, etag=result.etag, body=result.response_body,
                    ref={"workspaceId": ws.get("id")}, now=now,
                )
            return result

    def library_cleanup(self, *, now: str, tenant_id: Optional[str] = None, workspace_scope: bool = True) -> Dict[str, int]:
        from .library_repository import PostgresLibraryRepository

        repo = PostgresLibraryRepository(self.schema, connect=self._connect)
        with self.transaction():
            removed_previews, active_ins_ids = (
                self.prune_library_previews(now, tenant_id=tenant_id) if workspace_scope else (0, [])
            )
            removed = repo.prune(now, tenant_id=tenant_id, active_preview_installation_ids=active_ins_ids)
            removed["previews"] = removed_previews
            return removed

    def list_library_audit(self, tenant_id: str, *, asset_id: Optional[str] = None) -> List[Dict[str, Any]]:
        from .library_repository import PostgresLibraryRepository

        return PostgresLibraryRepository(self.schema, connect=self._connect).list_audit(tenant_id, asset_id=asset_id)

    def library_quota_snapshot(self, tenant_id: str, user_id: str, now: str) -> Dict[str, Any]:
        from .library_repository import PostgresLibraryRepository

        return PostgresLibraryRepository(self.schema, connect=self._connect).quota_snapshot(tenant_id, user_id, now)

    def user_retained_payload_bytes(self, tenant_id: str, user_id: str) -> int:
        from .library_repository import PostgresLibraryRepository

        return PostgresLibraryRepository(self.schema, connect=self._connect).user_retained_payload_bytes(
            tenant_id, user_id
        )

    def tenant_retained_bytes(self, tenant_id: str) -> int:
        from .library_repository import PostgresLibraryRepository

        return PostgresLibraryRepository(self.schema, connect=self._connect).tenant_retained_bytes(tenant_id)

    def _backfill_legacy(self, conn: Any) -> None:
        """One-time, restartable cutover of ``library-v1`` + legacy receipts into the normalized SQL tables.

        Lock order matches the freeze: ``trading-room-v1 FOR UPDATE`` first, then the legacy ``library-v1`` row.
        Runs directly via SQL in the bootstrap transaction (no ``_lib_*`` working-store hydration).
        """
        from psycopg.types.json import Jsonb  # type: ignore[import]

        ws_row = conn.execute(
            f"SELECT payload FROM {self._table} WHERE state_id = %s FOR UPDATE", (self._STATE_ID,)
        ).fetchone()
        lib_row = conn.execute(
            f"SELECT payload FROM {self._table} WHERE state_id = %s FOR UPDATE", (self._LEGACY_LIBRARY_STATE_ID,)
        ).fetchone()
        ws_payload = _json_payload(ws_row[0] if ws_row else {})
        lib_payload = _json_payload(lib_row[0] if lib_row else {})
        legacy_ws_receipts = ws_payload.get("_idempotency_receipts") or {}
        if not lib_row and not legacy_ws_receipts:
            return
        ws_out = backfill_legacy_jsonb(
            conn, self.schema, ws_payload, lib_payload,
            build_preview_record=build_library_preview_proposal_record,
        )
        ws_clean = {attr: copy.deepcopy(ws_out.get(attr, {})) for attr in self._STATE_ATTRS}
        conn.execute(
            f"UPDATE {self._table} SET payload = %s, updated_at = now() WHERE state_id = %s",
            (Jsonb(ws_clean), self._STATE_ID),
        )
        if lib_row:
            conn.execute(
                f"UPDATE {self._table} SET state_id = %s, updated_at = now() WHERE state_id = %s",
                (self._RETIRED_LIBRARY_STATE_ID, self._LEGACY_LIBRARY_STATE_ID),
            )

    def _call(self, method: str, *args: Any, write: bool = False, **kwargs: Any) -> Any:
        """Run one Workspace store method on a private working copy inside the ambient (or fresh) TX."""
        uow = current_uow()
        if uow is not None:
            return self._run(uow.connection, method, args, kwargs, write)
        with self._connect() as conn:
            return self._run(conn, method, args, kwargs, write)

    def _run(self, conn: Any, method: str, args: Tuple[Any, ...], kwargs: Dict[str, Any], write: bool) -> Any:
        work = self._new_working_store()
        suffix = " FOR UPDATE" if write else ""
        row = conn.execute(
            f"SELECT payload FROM {self._table} WHERE state_id = %s{suffix}",
            (self._STATE_ID,),
        ).fetchone()
        self._load_into(work, row[0] if row else {})
        result = getattr(work, method)(*args, **kwargs)
        if write:
            from psycopg.types.json import Jsonb  # type: ignore[import]
            conn.execute(
                f"UPDATE {self._table} SET payload = %s, updated_at = now() WHERE state_id = %s",
                (Jsonb(self._payload_of(work)), self._STATE_ID),
            )
        return copy.deepcopy(result)


_DELEGATED_MUTATORS = frozenset({
    "upsert_decision_event", "create_decision_event_if_absent", "record_trader_decision", "upsert_intent",
    "set_intent_state", "upsert_handoff", "withdraw_intent",
    "apply_paper_execution_state", "reconcile_paper_execution_fill",
    "upsert_workspace_proposal",
    "upsert_workspace", "upsert_widget_revision_proposal",
    "record_workspace_version", "supersede_pending_proposals_for_workspace",
    "record_workspace_revision_decision",
    "put_library_preview", "update_library_preview_status", "prune_library_previews",
})
_DELEGATED_READERS = frozenset({
    "get_decision_event", "list_decision_events", "get_intent",
    "get_intent_state", "get_handoff", "list_handoffs_for_intent",
    "list_paper_execution_handoffs", "list_trader_paper_book_records",
    "get_workspace_proposal_record", "get_workspace_proposal_generation_meta",
    "get_workspace_record", "get_workspace_for_strategy", "list_workspaces",
    "get_widget_revision_proposal_record",
    "list_workspace_version_records", "get_workspace_version_record",
    "list_workspace_revision_decisions", "list_workspace_revision_proposals",
    "get_library_preview", "list_library_previews",
})


def _make_delegate(name: str, write: bool) -> Any:
    inner = getattr(TradingRoomStore, name)

    @functools.wraps(inner)
    def delegate(self: "PostgresTradingRoomStore", *args: Any, **kwargs: Any) -> Any:
        return self._call(name, *args, write=write, **kwargs)

    return delegate


for _name in sorted(_DELEGATED_MUTATORS | _DELEGATED_READERS):
    setattr(PostgresTradingRoomStore, _name, _make_delegate(_name, _name in _DELEGATED_MUTATORS))
del _name


def _json_payload(payload: Any) -> Dict[str, Any]:
    if isinstance(payload, str):
        import json
        payload = json.loads(payload)
    return payload or {}


def make_trading_room_store(
    backend: Optional[str] = None,
    dsn: Optional[str] = None,
    schema: Optional[str] = None,
) -> TradingRoomStore:
    """Construct the configured store; memory remains the safe default."""
    resolved = (backend or os.environ.get(BACKEND_ENV, "off")).strip().lower()
    if resolved in {"off", "false", "disabled", "none", ":memory:", ""}:
        store = TradingRoomStore()
        _logger.info("Agora trading-room store initialized backend=memory store=%s", type(store).__name__)
        return store
    if resolved == "postgres":
        resolved_dsn = dsn or os.environ.get(DSN_ENV, "")
        if not resolved_dsn:
            raise RuntimeError(f"{DSN_ENV} must be set when {BACKEND_ENV}=postgres")
        resolved_schema = schema or os.environ.get(SCHEMA_ENV, DEFAULT_SCHEMA)
        store = PostgresTradingRoomStore(dsn=resolved_dsn, schema=resolved_schema)
        _logger.info(
            "Agora trading-room store initialized backend=postgres store=%s schema=%s",
            type(store).__name__, resolved_schema,
        )
        return store
    raise RuntimeError(f"Unknown {BACKEND_ENV}={resolved!r}; expected 'off' or 'postgres'")
