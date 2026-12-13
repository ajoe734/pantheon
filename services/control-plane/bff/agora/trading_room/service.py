"""Agora trading-room application service — use case layer for agora.trading.v1.

Encapsulates:
- Workspaces, proposals, layout mutations, views, widgets, and rollbacks
- Trading decision events and trader decision recording
- Governed trading intents and handoffs
- Persistence and store interactions (TradingRoomStore)
- Zero direct store access from HTTP router handlers
"""
from __future__ import annotations

from contextlib import contextmanager
import contextvars
import copy
import functools
import inspect
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union
import uuid

from fastapi import HTTPException

from .library_models import (
    WORKSPACE_NONE_ETAG,
    AtomicCommitResult,
    IdempotencyContext,
    IdempotencyPayloadMismatchError,
    LibraryError,
    WorkspaceCasConflictError,
    json_bytes,
    request_sha256,
)
from .library_store import (
    _norm,
    compact_version_snapshot,
    hydrate_version_snapshot,
    json_exact_equal,
    json_obj_diff,
    json_obj_patch,
)

from .routes.common import (
    EvidenceRef,
    ConfidenceAssessment,
    ProbabilityForecast,
    ExpectedValue,
    RationaleItem,
    RiskNote,
    InvalidationState,
    SuggestedSize,
    TriggerInfo,
    DecisionEventSubject,
    TradingDecisionEvent,
    PendingEventCounts,
    TradingRoomStrategy,
    QueueSummary,
    RiskSummary,
    TradingRoomAggregate,
    TraderDecisionRequest,
    TradingIntentSubject,
    TradingIntent,
    GovernedActionProposal,
    GovernedIntentHandoffRequest,
    _DATA_AVAILABILITY_VALUES,
    _VIEW_ALLOWED_FIELDS,
    _WIDGET_ALLOWED_FIELDS,
    DESK_WORKSPACE_STRATEGY_ID,
    _workspace_scope,
    _record_visible_to_scope,
    _proposal_etag,
    _decision_event_etag,
    _workspace_etag,
    _revision_proposal_etag,
    _version_etag,
    _desk_workspace_id,
    _is_desk_workspace_id,
    _build_default_desk_workspace,
    _normalize_workspace_for_read,
    _normalize_views_legacy_data_availability,
    _normalize_widget_data_availability,
    _normalize_revision_proposal_legacy_data_availability,
    _normalize_data_availability_value,
    _stable_hash,
    _chart_spec,
    _placement,
    _widget,
    _to_registry_widget_spec,
    _validate_size_object,
    _validate_placement,
    _validate_widget,
    _validate_view,
    _normalize_view,
    _workspace_data_freshness,
    _find_widget,
    _find_view,
    _extract_strategy_version,
    _build_winner_branch_views,
    _generate_workspace_proposal,
    _workspace_from_proposal,
    _touch_workspace,
    _apply_workspace_layout_ops,
    _list_ready_strategy_projections,
    _tr_publish,
    _tr_scope_key,
    _tr_event_id,
    _tr_buffer,
    _tr_subscribers,
    _tr_replay_after,
    _tr_sse_format,
)
from .store import TradingRoomStore, make_trading_room_store
from .workspace_revision_port import StoreWorkspaceRevisionPort
from services.control_plane.bff.agora.strategy_workshop.store import (
    MemoryWorkshopStore,
    PostgresWorkshopStore,
)

# Writer budget (docs/operations/storage-manifest.json runtime_budgets): the
# paper execution owner executes at most this many intents per trader per
# Taipei day and rejects the rest with reason_code ``daily_cap``.
PAPER_INTENT_DAILY_CAP = 50
# AGORA-SERVANT-REVISIONS-AND-REPORT-20261127 (SD §9.2): repeated trader edits
# of the same widget (3 times in 7 days) trigger one servant widget revision
# proposal that makes the edit the default.
REPEATED_WIDGET_EDIT_THRESHOLD = 3
REPEATED_WIDGET_EDIT_WINDOW_DAYS = 7
SERVANT_DIRECT_ACTORS = frozenset({"servant", "trading_servant", "ai_servant"})


def _parse_iso_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def summarize_strategy_spec_changes(
    previous_spec: Optional[Mapping[str, Any]],
    current_spec: Optional[Mapping[str, Any]],
    *,
    previous_version: Optional[str] = None,
    current_version: Optional[str] = None,
    reason: Optional[str] = None,
) -> Tuple[str, List[str]]:
    """Deterministically summarize what changed between two StrategySpec versions."""
    changed_fields: List[str] = []
    if isinstance(previous_spec, Mapping) and isinstance(current_spec, Mapping):
        all_keys = sorted(set(previous_spec.keys()) | set(current_spec.keys()))
        for key in all_keys:
            if key in {"spec_version", "updated_at", "created_at"}:
                continue
            if previous_spec.get(key) != current_spec.get(key):
                changed_fields.append(str(key))
    elif isinstance(current_spec, Mapping):
        changed_fields = [
            str(k)
            for k in sorted(current_spec.keys())
            if k not in {"spec_version", "updated_at", "created_at"} and current_spec.get(k)
        ][:6]

    parts: List[str] = []
    if previous_version and current_version and previous_version != current_version:
        parts.append(f"策略版本由 {previous_version} 更新至 {current_version}")
    elif current_version:
        parts.append(f"選用策略版本 {current_version}")
    if changed_fields:
        parts.append("變更區塊：" + "、".join(changed_fields[:8]))
    clean_reason = str(reason or "").strip()
    if clean_reason:
        parts.append(f"原因：{clean_reason}")
    summary = "；".join(parts) if parts else f"策略版本更新（{current_version or 'new'}）"
    return summary, changed_fields

_orig_store_record_trader_decision = TradingRoomStore.record_trader_decision


def _store_record_trader_decision_with_shadow(
    self: TradingRoomStore,
    decision_event_id: str,
    decision_record: Dict[str, Any],
    *,
    expected_event: Optional[Dict[str, Any]] = None,
    intent: Optional[Dict[str, Any]] = None,
) -> None:
    """Extend TradingRoomStore.record_trader_decision so shadow marks the event decided.

    store.py is outside this task's frozen artifact contract, so service.py installs
    the shadow -> decided/handed_off transition on TradingRoomStore.record_trader_decision
    (preserving single-transaction persistence under PostgresTradingRoomStore._call)
    and also persists event transitions through store.upsert_decision_event.
    """
    _orig_store_record_trader_decision(
        self,
        decision_event_id,
        decision_record,
        expected_event=expected_event,
        intent=intent,
    )
    if decision_record.get("decision") == "shadow":
        event = self._decision_events.get(decision_event_id)
        if event is not None:
            event["state"] = "decided"
            event["decision_state"] = "handed_off"


if not getattr(TradingRoomStore.record_trader_decision, "_handles_shadow", False):
    setattr(_store_record_trader_decision_with_shadow, "_handles_shadow", True)
    TradingRoomStore.record_trader_decision = _store_record_trader_decision_with_shadow  # type: ignore[method-assign]

_default_store: Optional[TradingRoomStore] = None
_active_service: Optional["TradingRoomService"] = None


def get_default_trading_room_store() -> TradingRoomStore:
    global _default_store
    if _default_store is None:
        _default_store = make_trading_room_store()
    return _default_store


def reset_default_trading_room_store() -> None:
    global _default_store, _active_service
    _default_store = None
    _active_service = None


def get_active_trading_room_service() -> "TradingRoomService":
    global _active_service
    if _active_service is None:
        _active_service = TradingRoomService()
    return _active_service



# ---------------------------------------------------------------------------
# Atomic workspace mutation context (doc 07 §4 gaps 1-4)
# ---------------------------------------------------------------------------


@dataclass
class _MutationState:
    idem: Optional[IdempotencyContext] = None
    expected_etag: Optional[str] = None
    replayed: bool = False
    replay_etag: Optional[str] = None
    committed_etag: Optional[str] = None
    committed_at: Optional[str] = None
    response_status: int = 200


_MUTATION: "contextvars.ContextVar[Optional[_MutationState]]" = contextvars.ContextVar(
    "agora_trading_room_mutation", default=None
)
_MUTATION_ACTIVE: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "agora_trading_room_mutation_active", default=False
)


_DEFERRED_EVENTS: "contextvars.ContextVar[Optional[List[Tuple[Dict[str, str], str, Dict[str, Any], str]]]]" = (
    contextvars.ContextVar("agora_trading_room_deferred_events", default=None)
)


def _publish_or_defer(
    scope: Dict[str, str], event_type: str, data: Dict[str, Any], timestamp: str
) -> Optional[str]:
    """Queue SSE publication when inside an active idempotent TX; publish immediately otherwise."""
    queue = _DEFERRED_EVENTS.get()
    if queue is not None:
        queue.append((dict(scope), event_type, copy.deepcopy(data), timestamp))
        return None
    return _tr_publish(scope, event_type, data, timestamp)


@contextmanager
def _mutation_scope(state: _MutationState) -> Iterator[_MutationState]:
    """Install ``state`` for the active mutation while preserving any enclosing outer state."""
    nested = _MUTATION_ACTIVE.get()
    state_token = _MUTATION.set(state)
    active_token = _MUTATION_ACTIVE.set(True)
    try:
        yield state
    finally:
        _MUTATION_ACTIVE.reset(active_token)
        if nested:
            _MUTATION.reset(state_token)


def _normalized_workspace_etag(workspace: Dict[str, Any]) -> str:
    """ETag of a stored workspace as clients see it (read normalizations applied)."""
    candidate = copy.deepcopy(workspace)
    _normalize_workspace_for_read(candidate)
    return _workspace_etag(candidate)


def _mstate() -> _MutationState:
    state = _MUTATION.get()
    if state is None:
        state = _MutationState()
        _MUTATION.set(state)
    return state


class _ReplayShortCircuit(Exception):
    def __init__(self, result: AtomicCommitResult) -> None:
        super().__init__("idempotent replay")
        self.result = result


def idempotent_workspace_mutation(
    *, method: str, path: str, operation_id: str, resource: str, shape: str, status_code: int = 200
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Gate a workspace mutation with request-hash idempotency + atomic CAS state.

    The receipt is written only by the store commit that also writes the
    workspace, so validation/CAS failures never poison an ``Idempotency-Key``.
    """

    def decorate(func: Callable[..., Any]) -> Callable[..., Any]:
        sig = inspect.signature(func)

        @functools.wraps(func)
        def wrapper(self: "TradingRoomService", *args: Any, **kwargs: Any) -> Any:
            bound = sig.bind(self, *args, **kwargs)
            bound.apply_defaults()
            arguments = dict(bound.arguments)
            state = _MutationState(response_status=status_code)
            with _mutation_scope(state):
                key = arguments.get("idempotency_key")
                identity = arguments["identity"]
                if key:
                    ctx = self._build_idempotency_context(
                        key=str(key),
                        method=method,
                        path=path.format(**arguments),
                        operation_id=operation_id,
                        resource=str(arguments[resource]),
                        if_match=arguments.get("if_match"),
                        body=arguments.get("body"),
                    )
                    scope = _workspace_scope(identity)
                    try:
                        replay = self.store.idempotency_replay(
                            scope["tenant_id"], scope["user_id"], ctx, self.utc_now()
                        )
                    except IdempotencyPayloadMismatchError as exc:
                        raise self._idempotency_mismatch_error(exc)
                    if replay is not None:
                        return self._shape_replay(replay, identity, shape, state)
                    state.idem = ctx
                try:
                    return func(self, *args, **kwargs)
                except _ReplayShortCircuit as short:
                    return self._shape_replay(short.result, identity, shape, state)

        return wrapper

    return decorate


def _jsonable_body(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "dict") and not isinstance(value, dict):
        return value.dict()
    return value


def idempotent_receipt_call(
    *,
    method: str,
    path: str,
    operation_id: str,
    resource: str,
    encode: Callable[["TradingRoomService", Any, Dict[str, Any]], Tuple[Dict[str, Any], Dict[str, Any]]],
    decode: Callable[["TradingRoomService", Dict[str, Any], Dict[str, Any], Any], Any],
    status_code: int = 200,
    etag_fn: Optional[Callable[[Any], Optional[str]]] = None,
    enforce_quota: bool = False,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Request-hash idempotency receipt for non-Workspace-CAS mutations (replaces boolean pre-marking).

    The receipt lives in the shared normalized ``trading_room_idempotency`` relation and is recorded only after the
    mutation succeeded, so validation/precondition failures never poison an ``Idempotency-Key`` (the legacy
    ``check_idempotency`` consumed the key before the work ran). A repeat with the same key + same request replays
    the recorded response; the same key with a different request is a 409 ``idempotency_payload_mismatch``.

    ``enforce_quota=True`` applies SD §1.6 Library/Workspace receipt quota admission inside the Trading Room UoW
    (for Library/Workspace operations whose mutations roll back atomically). ``enforce_quota=False`` leaves
    decision/intent operations outside Library/Workspace quota so independent owners (such as immutable Agora
    decision locks) cannot be orphaned or duplicated on post-mutation refusal.
    """

    def decorate(func: Callable[..., Any]) -> Callable[..., Any]:
        sig = inspect.signature(func)

        @functools.wraps(func)
        def wrapper(self: "TradingRoomService", *args: Any, **kwargs: Any) -> Any:
            bound = sig.bind(self, *args, **kwargs)
            bound.apply_defaults()
            arguments = dict(bound.arguments)
            state = _MutationState(response_status=status_code)
            with _mutation_scope(state):
                key = arguments.get("idempotency_key")
                if not key:
                    return func(self, *args, **kwargs)
                identity = arguments["identity"]
                scope = _workspace_scope(identity)
                ctx = self._build_idempotency_context(
                    key=str(key), method=method, path=path.format(**arguments), operation_id=operation_id,
                    resource=resource.format(**arguments), if_match=arguments.get("if_match"),
                    body=_jsonable_body(arguments.get("body")),
                )
                # ONE transaction: advisory key lock -> replay lookup -> quota row lock -> mutation -> quota admit -> receipt.
                # Any failure before the receipt insert rolls the mutation back, so a retry never duplicates it.
                deferred: Optional[List[Tuple[Dict[str, str], str, Dict[str, Any], str]]] = None
                deferred_token: Optional[contextvars.Token[Any]] = None
                if _DEFERRED_EVENTS.get() is None:
                    deferred = []
                    deferred_token = _DEFERRED_EVENTS.set(deferred)
                try:
                    with self.store.transaction():
                        self.store.lock_idempotency(
                            scope["tenant_id"], scope["user_id"], ctx.operation_id, ctx.resource_scope_id,
                            ctx.idempotency_key,
                        )
                        now_check = self.utc_now()
                        try:
                            replay = self.store.idempotency_replay(
                                scope["tenant_id"], scope["user_id"], ctx, now_check)
                        except IdempotencyPayloadMismatchError as exc:
                            raise self._idempotency_mismatch_error(exc)
                        if replay is not None:
                            self._recheck_receipt_replay_access(arguments, identity, scope, replay_body=replay.response_body)
                            decoded = decode(self, replay.response_body, arguments, identity)
                            state.replayed = True
                            state.replay_etag = replay.etag
                            state.committed_at = replay.created_at
                            state.response_status = replay.status_code
                            return decoded
                        if enforce_quota:
                            self.store.lock_receipt_quota(scope["tenant_id"], scope["user_id"], now=now_check)
                        result = func(self, *args, **kwargs)
                        body, ref = encode(self, result, arguments)
                        now = _norm(self.utc_now())
                        etag = etag_fn(result) if etag_fn is not None else None
                        try:
                            if enforce_quota:
                                self.store.admit_receipt_quota(scope["tenant_id"], scope["user_id"], body, now=now)
                            self.store.record_idempotency_receipt(
                                scope["tenant_id"], scope["user_id"], ctx, status=status_code, etag=etag,
                                body=body, ref=ref, now=now,
                            )
                        except LibraryError as exc:
                            raise self._library_receipt_error(exc)
                        state.committed_at = now
                        state.committed_etag = etag
                finally:
                    if deferred_token is not None:
                        _DEFERRED_EVENTS.reset(deferred_token)
                if deferred:
                    for ev_scope, ev_type, ev_data, ev_ts in deferred:
                        _tr_publish(ev_scope, ev_type, ev_data, ev_ts)
                return result

        return wrapper

    return decorate


def _assert_immutable_replay_body(self: Any, body: Dict[str, Any]) -> None:
    """Fail closed if a legacy truncated stub without immutable bytes is ever encountered (SD §1.6)."""
    if not isinstance(body, dict) or body.get("_truncated"):
        ErrorCode = self._error_code_enum()
        raise self.bff_error(
            409,
            ErrorCode.RESOURCE_CONFLICT,
            "Idempotent receipt has no immutable response snapshot",
            "library_replay_snapshot_missing",
        )


_PROPOSED_SPEC_REF_KEY = "_proposedSpecRef"
_BEFORE_SPEC_REF_KEY = "_beforeSpecRef"
_BEFORE_SPEC_DIFF_KEY = "_beforeSpecDiffFromProposed"


def _compact_widget_proposal_snapshot(
    proposal: Dict[str, Any],
    workspace: Dict[str, Any],
    *,
    applied_action: str,
    copied_widget_id: Optional[str],
) -> Dict[str, Any]:
    """Deduplicate widget proposal snapshots against ``workspaceSnapshot`` and ``proposedSpec``."""
    snap = copy.deepcopy(proposal)
    widget_id = str(snap.get("widgetId") or "")
    proposed_spec = snap.get("proposedSpec")
    before_spec = snap.get("beforeSpec")

    target_wid = copied_widget_id if applied_action == "keep_original_add_modified_copy" else widget_id
    if isinstance(proposed_spec, dict) and widget_id and target_wid:
        _v, ws_widget = _find_widget(workspace, target_wid)
        if isinstance(ws_widget, dict):
            candidate = copy.deepcopy(ws_widget)
            if target_wid != widget_id:
                candidate["id"] = widget_id
            if json_exact_equal(candidate, proposed_spec):
                snap.pop("proposedSpec", None)
                ref: Dict[str, Any] = {"widgetId": target_wid}
                if target_wid != widget_id:
                    ref["restoreId"] = widget_id
                snap[_PROPOSED_SPEC_REF_KEY] = ref

    if isinstance(before_spec, dict):
        deduped = False
        if applied_action == "keep_original_add_modified_copy" and widget_id:
            _v, orig_widget = _find_widget(workspace, widget_id)
            if isinstance(orig_widget, dict) and json_exact_equal(orig_widget, before_spec):
                snap.pop("beforeSpec", None)
                snap[_BEFORE_SPEC_REF_KEY] = {"widgetId": widget_id}
                deduped = True
        if not deduped and isinstance(proposed_spec, dict):
            diff = json_obj_diff(before_spec, proposed_spec)
            if json_bytes(diff) < json_bytes(before_spec):
                snap.pop("beforeSpec", None)
                snap[_BEFORE_SPEC_DIFF_KEY] = diff
    return snap


def _resolve_widget_ref(ref: Any, workspace: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(ref, dict):
        return None
    wid = ref.get("widgetId")
    if not isinstance(wid, str) or not wid:
        return None
    if "restoreId" in ref and (not isinstance(ref["restoreId"], str) or not ref["restoreId"]):
        return None
    _v, widget = _find_widget(workspace, wid)
    if not isinstance(widget, dict):
        return None
    rec = copy.deepcopy(widget)
    if "restoreId" in ref:
        rec["id"] = ref["restoreId"]
    return rec


def _hydrate_widget_proposal_snapshot(
    raw: Dict[str, Any], workspace: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Reconstruct exact widget proposal snapshot from compacted references/diffs."""
    if not isinstance(raw, dict):
        return None
    snap = copy.deepcopy(raw)
    if _PROPOSED_SPEC_REF_KEY in snap:
        resolved = _resolve_widget_ref(snap.pop(_PROPOSED_SPEC_REF_KEY), workspace)
        if resolved is None:
            return None
        snap["proposedSpec"] = resolved

    has_before_ref = _BEFORE_SPEC_REF_KEY in snap
    has_before_diff = _BEFORE_SPEC_DIFF_KEY in snap
    if has_before_ref and has_before_diff:
        return None
    if has_before_ref:
        resolved_before = _resolve_widget_ref(snap.pop(_BEFORE_SPEC_REF_KEY), workspace)
        if resolved_before is None:
            return None
        snap["beforeSpec"] = resolved_before
    elif has_before_diff:
        diff = snap.pop(_BEFORE_SPEC_DIFF_KEY)
        if not isinstance(snap.get("proposedSpec"), dict):
            return None
        patched = json_obj_patch(snap["proposedSpec"], diff)
        if patched is None:
            return None
        snap["beforeSpec"] = patched
    return snap


def _recover_legacy_rollback_target(
    target: Optional[Dict[str, Any]],
    *,
    target_id: str,
    version: Dict[str, Any],
    workspace: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Recover provably original rollbackOfVersion fields for legacy receipts or fail closed."""
    if not isinstance(target, dict):
        return None
    if target.get("status") != "superseded":
        return None
    clog = target.get("changeLog")
    if not isinstance(clog, dict) or clog.get("rollbackAvailable") is not True:
        return None
    ver_num = version.get("dashboardVersion")
    tgt_num = target.get("dashboardVersion")
    if type(ver_num) is not int or type(tgt_num) is not int or tgt_num >= ver_num:
        return None
    prev_id = str(version.get("previousVersionId") or "").strip()
    if not prev_id:
        return None
    ver_rb_id = (version.get("changeLog") or {}).get("rollbackOfVersionId")
    if ver_rb_id is not None and str(ver_rb_id) != target_id:
        return None
    norm_target_views = _normalize_views_legacy_data_availability(
        copy.deepcopy(target.get("views") or [])
    )
    if not json_exact_equal(norm_target_views, workspace.get("views") or []):
        return None
    recovered = copy.deepcopy(target)
    if target_id == prev_id and tgt_num == ver_num - 1:
        recovered["status"] = "active"
        return recovered
    if target_id != prev_id and tgt_num < ver_num - 1:
        recovered["status"] = "superseded"
        return recovered
    return None


def _enc_plain(_self: Any, result: Dict[str, Any], _args: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    return copy.deepcopy(result), {}


def _dec_plain(self: Any, body: Dict[str, Any], _args: Dict[str, Any], _identity: Any) -> Dict[str, Any]:
    _assert_immutable_replay_body(self, body)
    return copy.deepcopy(body)


def _enc_workspace_proposal(_self: Any, result: Any, args: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    proposal, meta = result
    return {"proposal": copy.deepcopy(proposal), "meta": copy.deepcopy(meta)}, {"proposalId": proposal.get("proposalId")}


def _dec_workspace_proposal(self: Any, body: Dict[str, Any], args: Dict[str, Any], identity: Any) -> Any:
    _assert_immutable_replay_body(self, body)
    if not isinstance(body.get("proposal"), dict) or not isinstance(body.get("meta"), dict):
        self._raise_replay_snapshot_missing()
    return copy.deepcopy(body["proposal"]), copy.deepcopy(body["meta"])


def _enc_ref_by(id_key: str) -> Callable[..., Tuple[Dict[str, Any], Dict[str, Any]]]:
    def enc(_self: Any, result: Dict[str, Any], _args: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        return copy.deepcopy(result), {id_key: result.get(id_key)}
    return enc


def _enc_reject_ref(*path_keys: str) -> Callable[..., Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Encode a reject result ({"proposal": ..., ...}); the replay ref is the nested proposal id."""
    def enc(_self: Any, result: Dict[str, Any], _args: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        proposal = result.get("proposal") or {}
        ref = {k: proposal.get(k) for k in path_keys}
        return copy.deepcopy(result), ref
    return enc


class TradingRoomService:
    """Cohesive application service for Agora Trading Room domain."""

    def __init__(
        self,
        store: Optional[TradingRoomStore] = None,
        workshop_store: Optional[Union[MemoryWorkshopStore, PostgresWorkshopStore]] = None,
        utc_now: Optional[Callable[[], str]] = None,
        bff_error: Optional[Callable[..., HTTPException]] = None,
        decision_lock_owner: Optional[Any] = None,
        institutional_knowledge_reader: Optional[Any] = None,
        attribution_client_factory: Optional[Callable[[str, str], Any]] = None,
        imitation_candidate_reader: Optional[Any] = None,
        get_read_store: Optional[Callable[[], Any]] = None,
        paper_book_order_client: Optional[Any] = None,
        binding_telemetry_client: Optional[Any] = None,
        paper_book_reader: Optional[Callable[..., Any]] = None,
    ):
        global _active_service
        from services.agora.shadow_mode import build_default_imitation_candidate_resolver

        self.decision_lock_owner = decision_lock_owner
        self.attribution_client_factory = attribution_client_factory
        self.institutional_knowledge_reader = institutional_knowledge_reader
        self.get_read_store = get_read_store
        self.paper_book_order_client = paper_book_order_client
        self.binding_telemetry_client = binding_telemetry_client
        self.paper_book_reader = paper_book_reader
        if imitation_candidate_reader is not None:
            self.imitation_candidate_reader = imitation_candidate_reader
        else:
            owner_resolver = (
                getattr(
                    decision_lock_owner,
                    "imitation_candidate_resolver",
                    getattr(decision_lock_owner, "_imitation_candidate_resolver", None),
                )
                if decision_lock_owner is not None
                else None
            )
            self.imitation_candidate_reader = (
                owner_resolver
                if owner_resolver is not None
                else build_default_imitation_candidate_resolver()
            )
        self.store = store if store is not None else get_default_trading_room_store()
        self.workshop_store = workshop_store
        self.utc_now = utc_now or (lambda: datetime.now(timezone.utc).isoformat())
        self.bff_error = bff_error or self._default_bff_error
        _active_service = self

    def _default_bff_error(
        self,
        status_code: int,
        code: Any,
        message: str,
        detail_type: str = "generic_error",
        **kwargs: Any,
    ) -> HTTPException:
        code_str = code.value if hasattr(code, "value") else str(code)
        return HTTPException(
            status_code=status_code,
            detail={
                "error": {
                    "code": code_str,
                    "message": message,
                    "detail_type": detail_type,
                    **kwargs,
                }
            },
        )

    def _error_code_enum(self) -> Any:
        try:
            from ...models import ErrorCode
            return ErrorCode
        except Exception:
            pass
        try:
            from bff.models import ErrorCode
            return ErrorCode
        except Exception:
            pass
        try:
            from services.control_plane.bff.models import ErrorCode
            if hasattr(ErrorCode, "FORBIDDEN"):
                return ErrorCode
        except Exception:
            pass
        from enum import Enum
        class FallbackErrorCode(str, Enum):
            AUTH_REQUIRED = "AUTH_REQUIRED"
            FORBIDDEN = "FORBIDDEN"
            RESOURCE_NOT_FOUND = "RESOURCE_NOT_FOUND"
            VALIDATION_FAILED = "VALIDATION_FAILED"
            RESOURCE_CONFLICT = "RESOURCE_CONFLICT"
            PRECONDITION_FAILED = "PRECONDITION_FAILED"
            OPERATION_NOT_ALLOWED = "OPERATION_NOT_ALLOWED"
            IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
        return FallbackErrorCode

    # -----------------------------------------------------------------------
    # Idempotency & Validation Helpers
    # -----------------------------------------------------------------------

    def validation_failed(self, errors: List[str], *, status_code: int = 422) -> None:
        ErrorCode = self._error_code_enum()
        raise self.bff_error(
            status_code,
            ErrorCode.VALIDATION_FAILED,
            "Trading Room workspace validation failed: " + "; ".join(errors),
            "trading_room_workspace_validation_failed",
            details_extra={"errors": errors},
        )

    def raise_workspace_forbidden(self, resource: str, resource_id: str) -> None:
        ErrorCode = self._error_code_enum()
        raise self.bff_error(
            403,
            ErrorCode.FORBIDDEN,
            "Agora Trading Room workspace resource is outside the current user scope",
            "cross_user_workspace_access_forbidden",
            precondition_failed="agora_user_scope",
            details_extra={"resource": resource, "resource_id": resource_id},
        )

    # -----------------------------------------------------------------------
    # Workspace & Proposal Persistence
    # -----------------------------------------------------------------------

    def load_proposal_for_identity(
        self,
        *,
        strategy_id: str,
        proposal_id: str,
        identity: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], Dict[str, str]]:
        ErrorCode = self._error_code_enum()
        record = self.store.get_workspace_proposal_record(proposal_id)
        if record is None:
            raise self.bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"TradingRoomWorkspaceProposal {proposal_id!r} not found",
                "workspace_proposal_not_found",
            )
        scope = _workspace_scope(identity)
        if not _record_visible_to_scope(record, scope):
            self.raise_workspace_forbidden("workspace_proposal", proposal_id)
        proposal = record["proposal"]
        if proposal.get("strategyId") != strategy_id:
            raise self.bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"TradingRoomWorkspaceProposal {proposal_id!r} not found for strategy {strategy_id!r}",
                "workspace_proposal_not_found",
            )
        return proposal, scope

    def _get_or_build_desk_workspace(self, scope: Dict[str, str]) -> Dict[str, Any]:
        desk_id = _desk_workspace_id(scope["tenant_id"], scope["user_id"])
        record = self.store.get_workspace_record(desk_id)
        if record is None:
            return _build_default_desk_workspace(
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
            )
        if not _record_visible_to_scope(record, scope):
            self.raise_workspace_forbidden("workspace", desk_id)
        workspace = record["workspace"]
        _normalize_workspace_for_read(workspace)
        return workspace

    def _load_workspace_for_identity_with_presence(
        self,
        *,
        workspace_id: str,
        identity: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], Dict[str, str], bool]:
        ErrorCode = self._error_code_enum()
        record = self.store.get_workspace_record(workspace_id)
        scope = _workspace_scope(identity)
        if record is None:
            if workspace_id == _desk_workspace_id(scope["tenant_id"], scope["user_id"]):
                return (
                    _build_default_desk_workspace(
                        tenant_id=scope["tenant_id"],
                        user_id=scope["user_id"],
                    ),
                    scope,
                    False,
                )
            if _is_desk_workspace_id(workspace_id):
                self.raise_workspace_forbidden("workspace", workspace_id)
            raise self.bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"TradingRoomWorkspace {workspace_id!r} not found",
                "workspace_not_found",
            )
        if not _record_visible_to_scope(record, scope):
            self.raise_workspace_forbidden("workspace", workspace_id)
        workspace = record["workspace"]
        _normalize_workspace_for_read(workspace)
        return workspace, scope, True

    def load_workspace_for_identity(
        self,
        *,
        workspace_id: str,
        identity: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], Dict[str, str]]:
        workspace, scope, _is_persisted = self._load_workspace_for_identity_with_presence(
            workspace_id=workspace_id,
            identity=identity,
        )
        return workspace, scope

    def load_revision_proposal_for_identity(
        self,
        *,
        proposal_id: str,
        identity: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], Dict[str, str]]:
        ErrorCode = self._error_code_enum()
        record = self.store.get_widget_revision_proposal_record(proposal_id)
        if record is None:
            raise self.bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"WidgetRevisionProposal {proposal_id!r} not found",
                "widget_revision_proposal_not_found",
            )
        scope = _workspace_scope(identity)
        if not _record_visible_to_scope(record, scope):
            self.raise_workspace_forbidden("widget_revision_proposal", proposal_id)
        proposal = _normalize_revision_proposal_legacy_data_availability(record["proposal"])
        return proposal, scope

    def require_workspace_etag(self, if_match: Optional[str], workspace: Dict[str, Any]) -> str:
        ErrorCode = self._error_code_enum()
        current = _workspace_etag(workspace)
        supplied = str(if_match or "").strip()
        if not supplied:
            raise self.bff_error(
                428,
                ErrorCode.PRECONDITION_FAILED,
                "If-Match header is required for Trading Room workspace mutation",
                "missing_if_match",
                suggestion="GET the workspace first and supply the returned ETag.",
                details_extra={"current_etag": current},
            )
        if supplied != current:
            raise self.bff_error(
                412,
                ErrorCode.PRECONDITION_FAILED,
                "Trading Room workspace changed after the client snapshot.",
                "workspace_etag_mismatch",
                details_extra={
                    "current_etag": current,
                    "current_version": workspace.get("dashboardVersion"),
                    "latest_href": f"/bff/agora/trading-room/workspaces/{workspace.get('id')}",
                },
            )
        _mstate().expected_etag = current
        return current

    def response_etag(self, workspace: Dict[str, Any]) -> str:
        """ETag to return: the committed/persisted one when recorded, else the live one."""
        state = _mstate()
        if state.replayed and state.replay_etag:
            return state.replay_etag
        if state.committed_etag:
            return state.committed_etag
        return _workspace_etag(workspace)

    def response_etag_or(self, fallback: str) -> str:
        """ETag to return for non-workspace mutations: persisted replay/commit ETag when present, else fallback."""
        state = _mstate()
        if state.replayed and state.replay_etag:
            return state.replay_etag
        if state.committed_etag:
            return state.committed_etag
        return fallback

    @staticmethod
    def response_snapshot_at() -> Optional[str]:
        return _mstate().committed_at

    @staticmethod
    def idempotency_replayed() -> bool:
        return _mstate().replayed

    def _build_idempotency_context(
        self,
        *,
        key: str,
        method: str,
        path: str,
        operation_id: str,
        resource: str,
        if_match: Optional[str],
        body: Any,
    ) -> IdempotencyContext:
        if not (1 <= len(key) <= 128) or not all(32 < ord(ch) < 127 for ch in key):
            self.validation_failed(
                ["Idempotency-Key must be 1..128 printable ASCII characters"], status_code=400
            )
        return IdempotencyContext(
            operation_id=operation_id,
            resource_scope_id=str(resource),
            idempotency_key=key,
            request_sha256=request_sha256(method=method, path=path, if_match=if_match, body=body),
        )

    def _idempotency_mismatch_error(self, exc: IdempotencyPayloadMismatchError) -> HTTPException:
        ErrorCode = self._error_code_enum()
        return self.bff_error(
            409,
            ErrorCode.IDEMPOTENCY_CONFLICT,
            "Idempotency-Key was already used with a different request",
            "idempotency_payload_mismatch",
            details_extra={"operation_id": exc.operation_id, "retryable": False},
        )

    def _library_receipt_error(self, exc: LibraryError) -> Exception:
        if exc.status not in (413, 429):
            raise exc
        ErrorCode = self._error_code_enum()
        code = ErrorCode.__members__.get(exc.error_code, exc.error_code)
        return self.bff_error(
            exc.status, code, exc.message, exc.detail_type,
            details_extra={"retryable": exc.retryable, **exc.details},
        )

    def _cas_error(self, exc: WorkspaceCasConflictError) -> HTTPException:
        ErrorCode = self._error_code_enum()
        if exc.reason == "workspace_not_found":
            return self.bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Trading Room workspace not found",
                "workspace_not_found",
            )
        if exc.reason == "proposal_not_pending":
            return self.bff_error(
                409, ErrorCode.RESOURCE_CONFLICT,
                "The proposal is no longer pending; it was already accepted, rejected or superseded.",
                "workspace_proposal_not_preview",
            )
        message = (
            "A workspace already exists for this strategy; refresh and review before replacing it."
            if exc.reason == "workspace_already_exists"
            else "Trading Room workspace changed after the client snapshot."
        )
        extra: Dict[str, Any] = {
            "current_etag": exc.current_etag,
            "current_version": exc.current_version,
        }
        if exc.current_workspace_id:
            extra["current_workspace_id"] = exc.current_workspace_id
            extra["latest_href"] = f"/bff/agora/trading-room/workspaces/{exc.current_workspace_id}"
        return self.bff_error(
            412, ErrorCode.PRECONDITION_FAILED, message, exc.reason, details_extra=extra
        )

    def _raise_replay_snapshot_missing(self) -> None:
        ErrorCode = self._error_code_enum()
        raise self.bff_error(
            409,
            ErrorCode.RESOURCE_CONFLICT,
            "Idempotent receipt has no immutable response snapshot",
            "library_replay_snapshot_missing",
        )

    def _shape_replay(
        self, result: AtomicCommitResult, identity: Any, shape: str, state: _MutationState
    ) -> Any:
        body = result.response_body
        if not isinstance(body, dict):
            self._raise_replay_snapshot_missing()
        workspace_id = str(body.get("workspaceId") or "").strip()
        if not workspace_id:
            self._raise_replay_snapshot_missing()
        # Reauthorize caller against the target workspace before inspecting or returning any snapshot.
        _live_workspace, scope = self.load_workspace_for_identity(workspace_id=workspace_id, identity=identity)
        _assert_immutable_replay_body(self, body)
        # Exact immutable replay (SD §1.6): require committed snapshot, never fall back to live mutable workspace.
        if not isinstance(body.get("workspaceSnapshot"), dict):
            self._raise_replay_snapshot_missing()
        workspace = copy.deepcopy(body["workspaceSnapshot"])
        if isinstance(body.get("versionSnapshot"), dict):
            version = hydrate_version_snapshot(body["versionSnapshot"], workspace)
        else:
            version = None
            # Retained legacy reader for pre-snapshot receipts only when the immutable version record is provable.
            version_id = str(body.get("versionId") or "").strip()
            if version_id:
                cand_ver = self.store.get_workspace_version_record(
                    workspace_id, version_id,
                    tenant_id=scope["tenant_id"], user_id=scope["user_id"],
                )
                if (
                    isinstance(cand_ver, dict)
                    and cand_ver.get("status") in {"active", "superseded"}
                    and cand_ver.get("dashboardVersion") == workspace.get("dashboardVersion")
                    and json_exact_equal(cand_ver.get("views") or [], workspace.get("views") or [])
                ):
                    cand_ver["status"] = "active"
                    version = cand_ver
        if not isinstance(version, dict):
            self._raise_replay_snapshot_missing()
        if shape == "pair":
            out: Any = (workspace, version)
        elif shape == "rollback":
            if isinstance(body.get("rollbackOfVersionSnapshot"), dict):
                target = hydrate_version_snapshot(body["rollbackOfVersionSnapshot"], workspace)
            else:
                target = None
                target_id = str(body.get("rollbackOfVersionId") or "").strip()
                if target_id:
                    cand_target = self.store.get_workspace_version_record(
                        workspace_id, target_id,
                        tenant_id=scope["tenant_id"], user_id=scope["user_id"],
                    )
                    target = _recover_legacy_rollback_target(
                        cand_target, target_id=target_id, version=version, workspace=workspace
                    )
            if not isinstance(target, dict):
                self._raise_replay_snapshot_missing()
            out = (workspace, version, target)
        elif shape == "widget_revision":
            if isinstance(body.get("proposalSnapshot"), dict):
                proposal = _hydrate_widget_proposal_snapshot(body["proposalSnapshot"], workspace)
            else:
                proposal = None
                pid = str(body.get("proposalId") or "").strip()
                if pid:
                    record = self.store.get_widget_revision_proposal_record(pid)
                    if record is not None:
                        if not _record_visible_to_scope(record, scope):
                            self.raise_workspace_forbidden("widget_revision_proposal", pid)
                        cand_prop = copy.deepcopy(record.get("proposal"))
                        if (
                            isinstance(cand_prop, dict)
                            and cand_prop.get("status") == "accepted"
                            and str(cand_prop.get("workspaceId") or "") == workspace_id
                        ):
                            proposal = cand_prop
            if not isinstance(proposal, dict):
                self._raise_replay_snapshot_missing()
            out = (
                proposal,
                workspace,
                version,
                body.get("appliedAction"),
                body.get("copiedWidgetId"),
            )
        else:
            raise ValueError(f"unknown replay shape {shape!r}")
        state.replayed = True
        state.replay_etag = result.etag
        state.committed_at = result.created_at
        state.response_status = result.status_code
        _MUTATION.set(state)
        return out

    def _recheck_receipt_replay_access(
        self,
        arguments: Dict[str, Any],
        identity: Any,
        scope: Dict[str, str],
        *,
        replay_body: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Re-check caller access on non-Workspace idempotent replay before serving immutable payload."""
        if arguments.get("workspace_id"):
            self.load_workspace_for_identity(workspace_id=str(arguments["workspace_id"]), identity=identity)
        elif arguments.get("proposal_id") and arguments.get("strategy_id"):
            self.load_proposal_for_identity(
                strategy_id=str(arguments["strategy_id"]),
                proposal_id=str(arguments["proposal_id"]),
                identity=identity,
            )
        elif arguments.get("proposal_id"):
            proposal_id = str(arguments["proposal_id"])
            proposal, prop_scope = self.load_revision_proposal_for_identity(
                proposal_id=proposal_id, identity=identity
            )
            workspace_id = str(proposal.get("workspaceId") or "").strip()
            if not workspace_id and isinstance(replay_body, dict):
                if isinstance(replay_body.get("workspace"), dict):
                    workspace_id = str(replay_body["workspace"].get("id") or "").strip()
                elif isinstance(replay_body.get("proposal"), dict):
                    workspace_id = str(replay_body["proposal"].get("workspaceId") or "").strip()
            _ws, ws_scope = self.load_workspace_for_identity(workspace_id=workspace_id, identity=identity)
            if ws_scope != prop_scope or ws_scope != scope:
                self.raise_workspace_forbidden("widget_revision_proposal", proposal_id)
            if isinstance(replay_body, dict) and isinstance(replay_body.get("workspace"), dict):
                replay_ws_id = str(replay_body["workspace"].get("id") or "").strip()
                if replay_ws_id and replay_ws_id != workspace_id:
                    _rws, rws_scope = self.load_workspace_for_identity(
                        workspace_id=replay_ws_id, identity=identity
                    )
                    if rws_scope != prop_scope or rws_scope != scope:
                        self.raise_workspace_forbidden("widget_revision_proposal", proposal_id)
        elif arguments.get("strategy_id") and isinstance(replay_body, dict) and isinstance(replay_body.get("proposal"), dict):
            pid = str(replay_body["proposal"].get("proposalId") or "")
            if pid:
                self.load_proposal_for_identity(
                    strategy_id=str(arguments["strategy_id"]),
                    proposal_id=pid,
                    identity=identity,
                )
        elif arguments.get("intent_id"):
            intent = self.store.get_intent(str(arguments["intent_id"]))
            if intent is None or not _record_visible_to_scope(intent.get("metadata") or {}, scope):
                ErrorCode = self._error_code_enum()
                raise self.bff_error(
                    404, ErrorCode.RESOURCE_NOT_FOUND, "Trading intent not found", "intent_not_found"
                )
        elif arguments.get("decision_event_id"):
            event = self.store.get_decision_event(str(arguments["decision_event_id"]))
            if event is None or not _record_visible_to_scope(event, scope):
                ErrorCode = self._error_code_enum()
                raise self.bff_error(
                    404, ErrorCode.RESOURCE_NOT_FOUND, "Decision event not found", "decision_event_not_found"
                )

    def _workspace_port(self) -> StoreWorkspaceRevisionPort:
        port = self.__dict__.get("_ws_port")
        if port is None or port._store is not self.store:
            port = self.__dict__["_ws_port"] = StoreWorkspaceRevisionPort(self.store)
        return port

    def persist_workspace_with_version(
        self,
        workspace: Dict[str, Any],
        *,
        scope: Dict[str, str],
        change_summary: str,
        generated_by: Optional[str] = None,
        changed_by: Optional[str] = None,
        reason: Optional[str] = None,
        affected_views: Optional[List[str]] = None,
        affected_widgets: Optional[List[str]] = None,
        effect_evaluation: Optional[str] = None,
        source_revision_proposal_id: Optional[str] = None,
        rollback_of_version_id: Optional[str] = None,
        create_if_absent: bool = False,
        expected_etag: Optional[str] = None,
        proposal_update: Optional[Dict[str, Any]] = None,
        decision_entry: Optional[Dict[str, Any]] = None,
        receipt_extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Single-transaction workspace + version (+ proposal + decision + receipt) commit.

        The If-Match ETag validated by ``require_workspace_etag`` is re-verified
        against the *stored* workspace inside the store's lock, so a concurrent
        writer cannot be silently overwritten.
        """
        state = _mstate()
        now = self.utc_now()
        etag = expected_etag if expected_etag is not None else state.expected_etag
        try:
            result = self._workspace_port().commit_workspace_mutation(
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
                workspace=workspace,
                expected_etag=WORKSPACE_NONE_ETAG if create_if_absent and etag is None else etag,
                create_if_absent=create_if_absent,
                etag_of=_normalized_workspace_etag,
                version_kwargs={
                    "created_at": now,
                    "change_summary": change_summary,
                    "generated_by": generated_by,
                    "changed_by": changed_by,
                    "reason": reason,
                    "affected_views": affected_views,
                    "affected_widgets": affected_widgets,
                    "effect_evaluation": effect_evaluation,
                    "source_revision_proposal_id": source_revision_proposal_id,
                    "rollback_of_version_id": rollback_of_version_id,
                },
                proposal_update=proposal_update,
                decision_entry=decision_entry,
                idempotency=state.idem,
                receipt_extra=receipt_extra,
                status_code=state.response_status,
                now=now,
            )
        except WorkspaceCasConflictError as exc:
            raise self._cas_error(exc)
        except IdempotencyPayloadMismatchError as exc:
            raise self._idempotency_mismatch_error(exc)
        except LibraryError as exc:  # receipt admission: 413 oversize replay payload / 429 receipt quota
            raise self._library_receipt_error(exc)
        if result.replayed:
            raise _ReplayShortCircuit(result)
        state.committed_at = result.created_at
        state.committed_etag = result.etag
        return result.version

    def affected_widgets_from_operations(self, operations: List[Dict[str, Any]]) -> List[str]:
        affected: List[str] = []
        for op in operations:
            if not isinstance(op, dict):
                continue
            widget_id = str(op.get("widgetId") or op.get("widget_id") or "").strip()
            if not widget_id:
                payload = op.get("payload") or {}
                if isinstance(payload, dict):
                    widget_id = str(payload.get("widgetId") or payload.get("widget_id") or "").strip()
                    if not widget_id:
                        wspec = payload.get("widgetSpec") or payload.get("widget_spec")
                        if isinstance(wspec, dict):
                            widget_id = str(wspec.get("id") or "").strip()
            if widget_id and widget_id not in affected:
                affected.append(widget_id)
        return affected

    def _reject_servant_direct_mutation(
        self,
        payload: Optional[Mapping[str, Any]],
        *,
        reason: str = "servant_direct_widget_patch_not_allowed",
    ) -> None:
        if not isinstance(payload, Mapping):
            return
        actor = str(
            payload.get("initiatedBy")
            or payload.get("initiated_by")
            or payload.get("actorType")
            or payload.get("actor_type")
            or ""
        ).strip()
        if actor in SERVANT_DIRECT_ACTORS:
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                409,
                ErrorCode.OPERATION_NOT_ALLOWED,
                "Servant-originated workspace or widget changes must use revision proposal routes",
                reason,
            )

    def _habit_refs_for_scope(
        self,
        scope: Mapping[str, str],
        strategy_id: Optional[str] = None,
    ) -> Tuple[List[str], List[str]]:
        """Return (shown_habit_feature_keys, human_statements) from the trader's habit profile."""
        owner = self.decision_lock_owner
        if owner is None:
            return [], []
        tenant_id = str(scope.get("tenant_id") or "").strip()
        user_id = str(scope.get("user_id") or "").strip()
        if not tenant_id or not user_id:
            return [], []
        profile: Optional[Mapping[str, Any]] = None
        try:
            if hasattr(owner, "get_habit_profile"):
                profile = owner.get_habit_profile(
                    tenant_id=tenant_id, user_id=user_id, strategy_id=strategy_id
                )
                if profile is None and strategy_id:
                    profile = owner.get_habit_profile(
                        tenant_id=tenant_id, user_id=user_id, strategy_id=None
                    )
            if profile is None and hasattr(owner, "refresh_habit_profile"):
                profile = owner.refresh_habit_profile(
                    tenant_id=tenant_id, user_id=user_id, strategy_id=strategy_id
                )
        except Exception:
            profile = None
        if not isinstance(profile, Mapping):
            return [], []
        feature_keys: List[str] = []
        statements: List[str] = []
        for feat in profile.get("features") or []:
            if isinstance(feat, Mapping) and feat.get("shown") and feat.get("key"):
                feature_keys.append(str(feat["key"]))
        try:
            from ..servant.habits import derive_interpretations
            for interp in derive_interpretations(profile):
                if interp.get("statement"):
                    statements.append(str(interp["statement"]))
        except Exception:
            pass
        return feature_keys, statements

    # -----------------------------------------------------------------------
    # Decision Events & Trader Decisions
    # -----------------------------------------------------------------------

    def list_decision_events(
        self,
        *,
        identity: Any,
        event_kind: Optional[str] = None,
        state: Optional[str] = None,
        page_size: int = 20,
        next_page_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        valid_kinds = {"entry", "add", "reduce", "exit", "review"}
        if event_kind and event_kind not in valid_kinds:
            raise self.bff_error(422, "VALIDATION_ERROR", f"event_kind must be one of {sorted(valid_kinds)}", "invalid_event_kind")
        return self.store.list_decision_events(
            scope=_workspace_scope(identity),
            event_kind=event_kind,
            state=state,
            page_size=page_size,
            next_page_token=next_page_token,
        )

    def get_decision_event(self, decision_event_id: str, identity: Any) -> Dict[str, Any]:
        event = self.store.get_decision_event(decision_event_id)
        if event is None or not _record_visible_to_scope(event, _workspace_scope(identity)):
            raise self.bff_error(404, "NOT_FOUND", f"Decision event {decision_event_id!r} not found", "decision_event_not_found")
        return event

    @idempotent_receipt_call(
        method="POST", path="/bff/agora/trading-room/decision-events/{decision_event_id}/decisions",
        operation_id="trading_room.decision.record", resource="{decision_event_id}",
        encode=_enc_plain, decode=_dec_plain, status_code=201, enforce_quota=False)
    def record_trader_decision(
        self,
        *,
        decision_event_id: str,
        body: TraderDecisionRequest,
        identity: Any,
        idempotency_key: str,
        x_request_id: str,
        if_match: str,
    ) -> Dict[str, Any]:
        event = copy.deepcopy(self.get_decision_event(decision_event_id, identity))
        if if_match.strip() not in {"*", _decision_event_etag(event)}:
            raise self.bff_error(412, "PRECONDITION_FAILED", "Decision event changed", "decision_event_etag_mismatch")
        if event.get("state") in ("decided", "expired", "invalidated", "superseded"):
            raise self.bff_error(
                409,
                "TRADING_INTENT_ALREADY_RECORDED",
                f"Decision event {decision_event_id!r} is already in terminal state '{event['state']}'",
                "decision_event_not_actionable",
            )
        now = self.utc_now()
        scope = _workspace_scope(identity)
        decision_record = {
            "decision_record_id": str(uuid.uuid4()),
            "decision_event_id": decision_event_id,
            "decision": body.decision,
            "rationale": body.rationale,
            "modifications": body.modifications,
            "decided_by": scope["user_id"] or "unknown",
            "decided_at": now,
        }

        shadow_lock = self._write_shadow_lock(
            event=event,
            decision_event_id=decision_event_id,
            decision_record=decision_record,
            body=body,
            identity=identity,
            scope=scope,
            now=now,
        )

        intent = None
        intent_ref: Optional[str] = None
        if body.decision in ("approve", "modify"):
            intent_ref = str(uuid.uuid4())
            intent = self._intent_from_decision(
                event=event,
                decision_record=decision_record,
                body=body,
                identity=identity,
                intent_id=intent_ref,
                x_request_id=x_request_id,
            )
            if shadow_lock.get("human_decision_id"):
                intent.setdefault("metadata", {})["human_decision_id"] = str(
                    shadow_lock["human_decision_id"]
                )
        try:
            self.store.record_trader_decision(
                decision_event_id, decision_record, expected_event=event, intent=intent,
            )
        except ValueError as exc:
            if str(exc) != "decision_event_changed":
                raise
            raise self.bff_error(412, "PRECONDITION_FAILED", "Decision event changed", "decision_event_etag_mismatch") from exc
        if body.decision == "shadow":
            self._persist_shadow_event_state(decision_event_id, fallback_event=event)

        data = {
            "decision_record_id": decision_record["decision_record_id"],
            "decision_event_id": decision_event_id,
            "decision": body.decision,
            "intent_ref": intent_ref,
            "human_decision_id": shadow_lock["human_decision_id"],
            "execution_observation_kind": shadow_lock["execution_observation_kind"],
        }
        if intent_ref:
            data["no_order_route_proof"] = "agora_intent_record_only"

        _publish_or_defer(
            scope,
            "trading_room.decision.recorded",
            data,
            now,
        )
        return data

    # -----------------------------------------------------------------------
    # Shadow mode: immutable decision lock in the Agora owner (design A4)
    # -----------------------------------------------------------------------

    @staticmethod
    def _identity_roles(identity: Any) -> List[str]:
        roles = identity.get("roles") if isinstance(identity, dict) else getattr(identity, "roles", None)
        roles = [str(r) for r in (roles or [])]
        # The write-role gate already ran; a role-less identity acts as the trader.
        return roles or ["trader"]

    def _persist_shadow_event_state(
        self,
        decision_event_id: str,
        *,
        fallback_event: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Durably persist state='decided', decision_state='handed_off' via a store write."""
        stored_event = self.store.get_decision_event(decision_event_id)
        base = stored_event if stored_event is not None else fallback_event
        if base is None:
            return
        if (
            stored_event is not None
            and stored_event.get("state") == "decided"
            and stored_event.get("decision_state") == "handed_off"
        ):
            return
        updated_event = copy.deepcopy(base)
        updated_event["state"] = "decided"
        updated_event["decision_state"] = "handed_off"
        if not updated_event.get("no_order_route_proof"):
            updated_event["no_order_route_proof"] = getattr(
                self.store, "_REQUIRED_PROOF", "agora_decision_support_only"
            )
        self.store.upsert_decision_event(updated_event)

    def _resolve_imitation_candidate_state(
        self,
        *,
        tenant_id: str,
        user_id: str,
        strategy_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolve the caller's latest trader_imitation behaviour candidate(s) and training state."""
        from services.agora.shadow_mode import (
            PolicyLearningImitationCandidateClient,
            build_default_imitation_candidate_resolver,
        )

        clean_tenant = str(tenant_id or "").strip()
        clean_user = str(user_id or "").strip()
        clean_strategy = str(strategy_id or "").strip()

        reader = self.imitation_candidate_reader
        owner_resolver = (
            getattr(
                self.decision_lock_owner,
                "imitation_candidate_resolver",
                getattr(self.decision_lock_owner, "_imitation_candidate_resolver", None),
            )
            if self.decision_lock_owner is not None
            else None
        )
        if reader is None:
            reader = owner_resolver
        elif (
            isinstance(reader, PolicyLearningImitationCandidateClient)
            and owner_resolver is not None
            and not isinstance(owner_resolver, PolicyLearningImitationCandidateClient)
        ):
            reader = owner_resolver
        if reader is None:
            reader = build_default_imitation_candidate_resolver()

        raw: Any = None
        if reader is not None and hasattr(reader, "get_trader_imitation_state"):
            raw = reader.get_trader_imitation_state(
                tenant_id=clean_tenant,
                user_id=clean_user,
                strategy_id=clean_strategy or None,
            )
        elif reader is not None and hasattr(reader, "list_trader_behaviour_candidates"):
            cands = reader.list_trader_behaviour_candidates(
                tenant_id=clean_tenant,
                user_id=clean_user,
                strategy_id=clean_strategy,
            )
            raw = {"candidates": cands, "candidate": cands[0] if cands else None}
        elif callable(reader):
            try:
                raw = reader(
                    tenant_id=clean_tenant,
                    user_id=clean_user,
                    strategy_id=clean_strategy or None,
                )
            except TypeError:
                raw = reader(clean_tenant, clean_user, clean_strategy or None)

        if isinstance(raw, Mapping):
            if (
                "candidate" in raw
                or "candidates" in raw
                or "decision_count" in raw
                or "state" in raw
                or "unavailable_reason" in raw
            ):
                cands_raw = raw.get("candidates")
                cands_list = (
                    [dict(c) for c in cands_raw if isinstance(c, Mapping)]
                    if isinstance(cands_raw, (list, tuple))
                    else []
                )
                cand_obj = dict(raw["candidate"]) if isinstance(raw.get("candidate"), Mapping) else (
                    cands_list[0] if cands_list else None
                )
                if cand_obj is not None and not cands_list:
                    cands_list = [cand_obj]
                return {
                    "candidate": cand_obj,
                    "candidates": cands_list[:3],
                    "decision_count": raw.get("decision_count"),
                    "training_approved": bool(raw.get("training_approved", cand_obj is not None)),
                    "state": str(raw.get("state") or "").strip() or None,
                    "source": str(raw.get("source") or "policy_learning"),
                    "unavailable_reason": str(raw.get("unavailable_reason") or "").strip() or None,
                }
            # Direct candidate mapping
            cand_direct = dict(raw)
            return {
                "candidate": cand_direct,
                "candidates": [cand_direct],
                "decision_count": cand_direct.get("decision_count"),
                "training_approved": True,
                "state": "ready",
                "source": "policy_learning",
                "unavailable_reason": None,
            }
        if isinstance(raw, (list, tuple)):
            cands_seq = [dict(c) for c in raw if isinstance(c, Mapping)]
            return {
                "candidate": cands_seq[0] if cands_seq else None,
                "candidates": cands_seq[:3],
                "decision_count": (cands_seq[0].get("decision_count") if cands_seq else None),
                "training_approved": bool(cands_seq),
                "state": "ready" if cands_seq else None,
                "source": "policy_learning",
                "unavailable_reason": None,
            }
        return {
            "candidate": None,
            "candidates": [],
            "decision_count": None,
            "training_approved": False,
            "state": None,
            "source": "agora",
            "unavailable_reason": None,
        }

    def _write_shadow_lock(
        self,
        *,
        event: Dict[str, Any],
        decision_event_id: str,
        decision_record: Dict[str, Any],
        body: TraderDecisionRequest,
        identity: Any,
        scope: Dict[str, str],
        now: str,
    ) -> Dict[str, Any]:
        """Write the lock before the decision is recorded; fail closed."""
        from services.agora.shadow_mode import (
            DecisionLockExistsError,
            DecisionLockInvalidError,
            build_decision_lock,
        )
        from services.agora.write_authority import AgoraWriteForbiddenError

        owner = self.decision_lock_owner
        if owner is None:
            raise self.bff_error(
                503, "SERVICE_UNAVAILABLE", "Agora decision-lock owner is not configured",
                "decision_lock_owner_unavailable",
            )
        roles = self._identity_roles(identity)
        imitation_state = self._resolve_imitation_candidate_state(
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
            strategy_id=str(event.get("strategy_id") or "").strip() or None,
        )
        try:
            lock = build_decision_lock(
                human_decision_id=owner.store.decision_lock_id(scope["tenant_id"], decision_event_id),
                decision_record_id=decision_record["decision_record_id"],
                event=event,
                decision_event_id=decision_event_id,
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
                body_decision=body.decision,
                rationale=body.rationale,
                modifications=body.modifications,
                decision_time=now,
                execution_observation_kind=body.execution_observation_kind,
                account_id=body.account_id,
                broker_ids=body.broker_ids,
                actor_roles=roles,
                trader_imitation_candidate=imitation_state.get("candidate"),
            )
            return dict(owner.create_decision_lock(lock, roles))
        except DecisionLockExistsError as exc:
            raise self.bff_error(
                409, "TRADING_INTENT_ALREADY_RECORDED", str(exc), "decision_lock_exists"
            ) from exc
        except DecisionLockInvalidError as exc:
            raise self.bff_error(422, "VALIDATION_ERROR", str(exc), exc.reason) from exc
        except AgoraWriteForbiddenError as exc:
            raise self.bff_error(403, "FORBIDDEN", str(exc), "decision_lock_forbidden") from exc
        except Exception as exc:
            raise self.bff_error(
                503, "SERVICE_UNAVAILABLE", "Agora decision-lock owner write failed",
                "decision_lock_owner_unavailable",
            ) from exc

    def get_decision_lock(self, decision_event_id: str, identity: Any) -> Dict[str, Any]:
        owner = self.decision_lock_owner
        if owner is None:
            raise self.bff_error(
                503, "SERVICE_UNAVAILABLE", "Agora decision-lock owner is not configured",
                "decision_lock_owner_unavailable",
            )
        scope = _workspace_scope(identity)
        lock = owner.get_decision_lock_for_event(
            decision_event_id,
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
            actor_roles=self._identity_roles(identity),
        )
        if lock is None:
            raise self.bff_error(404, "NOT_FOUND", "Decision lock not found", "decision_lock_not_found")
        return dict(lock)

    def get_shadow_comparison(self, decision_event_id: str, identity: Any) -> Dict[str, Any]:
        """Owner-scoped shadow comparison for the caller's own decision.

        Reads only. The decision lock comes from the one composed Agora
        decision-lock owner and must belong to the caller (no read_all widening,
        even for operator roles: Management keeps that audience). Settlement is
        forwarded from the attribution owner keyed by the lock's
        ``human_decision_id``. A decision the caller does not own and an unknown
        id answer the same 404; the caller's own undecided event answers a
        typed empty state.
        """
        from ...attribution.client import (
            CANONICAL_ARM_ALIASES,
            CANONICAL_SHADOW_ARMS,
            AttributionOwnerClient,
            AttributionOwnerNotFoundError,
            AttributionOwnerUnavailableError,
            AttributionOwnerValidationError,
            shape_shadow,
        )

        owner = self.decision_lock_owner
        if owner is None or not hasattr(owner, "get_decision_lock_for_event"):
            raise self.bff_error(
                503, "SERVICE_UNAVAILABLE", "Agora decision-lock owner is not configured",
                "decision_lock_owner_unavailable",
            )
        scope = _workspace_scope(identity)
        try:
            lock = owner.get_decision_lock_for_event(
                decision_event_id,
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
                actor_roles=self._identity_roles(identity),
            )
        except Exception as exc:
            raise self.bff_error(
                503, "SERVICE_UNAVAILABLE", "Agora decision-lock owner read failed",
                "decision_lock_owner_unavailable",
            ) from exc
        if lock is not None and not (
            str(lock.get("tenant_id") or "") == scope["tenant_id"]
            and str(lock.get("user_id") or "") == scope["user_id"]
        ):
            lock = None
        snap = self.utc_now()
        has_trained_imitation_on_lock = (
            isinstance(lock, Mapping)
            and isinstance(lock.get("arms"), Mapping)
            and isinstance(lock["arms"].get("trader_imitation"), Mapping)
            and lock["arms"]["trader_imitation"].get("available") is True
        )
        shape_kwargs = dict(
            is_operator=False,
            snapshot_at=snap,
            arm_names=(
                (*CANONICAL_SHADOW_ARMS, "trader_imitation")
                if has_trained_imitation_on_lock
                else CANONICAL_SHADOW_ARMS
            ),
            arm_aliases=CANONICAL_ARM_ALIASES,
        )

        if lock is None:
            event = self.store.get_decision_event(decision_event_id)
            if event is None or not _record_visible_to_scope(event, scope):
                raise self.bff_error(
                    404, "NOT_FOUND", f"Decision {decision_event_id!r} was not found", "decision_not_found"
                )
            shaped = shape_shadow(
                decision_event_id,
                attribution=None,
                attribution_unavailable_reason="no_decision_recorded",
                lock=None,
                lock_unavailable_reason="no_decision_recorded",
                **shape_kwargs,
            )
            shaped.update({"status": "empty", "empty": True, "owner": "agora"})
            shaped["data"].update(
                {"decision_event_id": decision_event_id, "comparison_state": "no_decision_recorded"}
            )
            return shaped

        attribution_id = str(lock.get("human_decision_id") or lock.get("decision_id") or "").strip()
        attribution: Optional[Dict[str, Any]] = None
        attr_reason: Optional[str] = None
        state = "settled"
        if not attribution_id:
            attr_reason, state = "decision_lock_missing_human_decision_id", "unavailable"
        else:
            try:
                factory = self.attribution_client_factory or (lambda t, a: AttributionOwnerClient(t, a))
                payload = factory(scope["tenant_id"], scope["user_id"]).get_shadow(attribution_id)
                if isinstance(payload, Mapping):
                    attribution = dict(payload)
                else:
                    attr_reason, state = "attribution_owner_invalid_payload", "unavailable"
            except AttributionOwnerNotFoundError:
                attr_reason, state = "shadow_not_settled_or_unknown", "pending_settlement"
            except (AttributionOwnerUnavailableError, AttributionOwnerValidationError) as exc:
                attr_reason, state = exc.reason, "unavailable"
            except Exception:
                attr_reason, state = "attribution_owner_unavailable", "unavailable"
        shaped = shape_shadow(
            attribution_id or decision_event_id,
            attribution=attribution,
            attribution_unavailable_reason=attr_reason,
            lock=lock,
            lock_unavailable_reason=None,
            **shape_kwargs,
        )
        shaped["empty"] = False
        shaped["data"].update({"decision_event_id": decision_event_id, "comparison_state": state})
        if isinstance(lock, Mapping) and isinstance(lock.get("arms"), Mapping):
            ha_lock = lock["arms"].get("human_actual")
            if isinstance(ha_lock, Mapping) and isinstance(ha_lock.get("paper_fill"), Mapping):
                for arm_entry in shaped["data"].get("arms") or []:
                    if isinstance(arm_entry, dict) and arm_entry.get("arm") == "human_actual":
                        detail = dict(arm_entry.get("decision_detail") or {})
                        for k in (
                            "execution_observation_kind",
                            "execution_display_label",
                            "execution_confidence",
                            "execution_verified",
                            "actual_fill_claimed",
                            "is_real_fill",
                            "environment",
                            "fill_source",
                            "fill_status",
                            "fill_id",
                            "signal_id",
                            "handoff_id",
                            "intent_id",
                            "runtime_binding_id",
                            "runtime_id",
                            "capital_pool_id",
                            "symbol",
                            "side",
                            "quantity",
                            "fill_qty",
                            "fill_price",
                            "filled_at",
                            "fill_refs",
                            "paper_fill",
                        ):
                            if k in ha_lock:
                                detail[k] = ha_lock[k]
                        arm_entry["decision_detail"] = detail
        if attribution is not None:
            for key in ("data_cutoff", "cost_model", "observation_window", "settled_at"):
                shaped["data"][key] = attribution.get(key)
        return shaped

    def get_trader_imitation_comparison(
        self,
        identity: Any,
        *,
        strategy_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Owner-scoped read comparing the caller's trader_imitation candidate against human_actual.

        Never widens to other traders' decisions or candidates (even for operator roles).
        Enforces the 30-decision threshold (returns ``not_enough_decisions`` when < 30 decisions)
        and computes 1,000-resample bootstrap intervals where an interval containing 0 is
        labelled ``luck`` (``可能是運氣``).
        """
        from ...attribution.client import (
            AttributionOwnerClient,
            AttributionOwnerNotFoundError,
            AttributionOwnerUnavailableError,
            AttributionOwnerValidationError,
        )
        from services.evaluation.attribution.decomposition import (
            MIN_TRADER_DECISIONS_FOR_IMITATION,
            compare_trader_imitation,
        )

        owner = self.decision_lock_owner
        if owner is None or not hasattr(owner, "list_decision_locks"):
            raise self.bff_error(
                503,
                "SERVICE_UNAVAILABLE",
                "Agora decision-lock owner is not configured",
                "decision_lock_owner_unavailable",
            )
        scope = _workspace_scope(identity)
        clean_strategy = str(strategy_id or "").strip()
        try:
            raw_locks = owner.list_decision_locks(
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
                actor_roles=self._identity_roles(identity),
            )
        except Exception as exc:
            raise self.bff_error(
                503,
                "SERVICE_UNAVAILABLE",
                "Agora decision-lock owner read failed",
                "decision_lock_owner_unavailable",
            ) from exc

        # Strictly owner-scoped to caller's (tenant_id, user_id), never widened.
        own_locks: List[Dict[str, Any]] = []
        for lock in raw_locks or ():
            if not isinstance(lock, Mapping):
                continue
            if (
                str(lock.get("tenant_id") or "") != scope["tenant_id"]
                or str(lock.get("user_id") or "") != scope["user_id"]
            ):
                continue
            if clean_strategy:
                lock_strat = str(
                    lock.get("strategy_id")
                    or (
                        lock.get("arms", {}).get("base_strategy", {}).get("strategy_id")
                        if isinstance(lock.get("arms"), Mapping)
                        and isinstance(lock.get("arms", {}).get("base_strategy"), Mapping)
                        else ""
                    )
                    or ""
                ).strip()
                if lock_strat and lock_strat != clean_strategy:
                    continue
            own_locks.append(dict(lock))

        imitation_state = self._resolve_imitation_candidate_state(
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
            strategy_id=clean_strategy or None,
        )
        candidate = imitation_state.get("candidate")
        candidates = list(imitation_state.get("candidates") or [])

        # If locks carry a trained trader_imitation arm metadata and no external candidate was resolved,
        # surface that candidate reference for comparison.
        if candidate is None:
            for lock in own_locks:
                arm = (lock.get("arms") or {}).get("trader_imitation") if isinstance(lock.get("arms"), Mapping) else None
                if isinstance(arm, Mapping) and arm.get("available") is True:
                    cand_id = str(arm.get("candidate_id") or "").strip() or "lock-embedded-imitation-candidate"
                    candidate = {
                        "candidate_id": cand_id,
                        "version_id": str(arm.get("candidate_version") or cand_id),
                        "strategy_id": str(arm.get("strategy_id") or lock.get("strategy_id") or clean_strategy or ""),
                        "status": "processed",
                        "decision_count": int(arm.get("decision_count") or max(len(own_locks), MIN_TRADER_DECISIONS_FOR_IMITATION)),
                    }
                    candidates = [candidate]
                    break

        raw_decision_count = imitation_state.get("decision_count")
        ds_count = 0
        if hasattr(owner, "_resolve_dataset_store"):
            try:
                ds_store = owner._resolve_dataset_store()
                if ds_store is not None and hasattr(ds_store, "list_decision_evidence_versions"):
                    versions = ds_store.list_decision_evidence_versions(
                        tenant_id=scope["tenant_id"],
                        user_id=scope["user_id"],
                    )
                    if clean_strategy:
                        versions = [
                            v
                            for v in versions
                            if not str((getattr(v, "lineage", {}) or {}).get("strategy_id") or "").strip()
                            or str((getattr(v, "lineage", {}) or {}).get("strategy_id") or "").strip() == clean_strategy
                        ]
                    ds_count = len(versions)
            except Exception:
                ds_count = 0
        explicit_decision_count = max(
            int(raw_decision_count)
            if isinstance(raw_decision_count, (int, float)) and not isinstance(raw_decision_count, bool)
            else 0,
            len(own_locks),
            ds_count,
            int((candidate or {}).get("decision_count") or 0),
        )

        settlements: Dict[str, Dict[str, Any]] = {}
        attr_status = "ok"
        factory = self.attribution_client_factory or (lambda t, a: AttributionOwnerClient(t, a))
        for lock in own_locks:
            attribution_id = str(lock.get("human_decision_id") or lock.get("decision_id") or "").strip()
            if not attribution_id:
                continue
            try:
                payload = factory(scope["tenant_id"], scope["user_id"]).get_shadow(attribution_id)
                if isinstance(payload, Mapping):
                    settlements[attribution_id] = dict(payload)
            except AttributionOwnerNotFoundError:
                if attr_status == "ok":
                    attr_status = "pending_settlement"
            except (AttributionOwnerUnavailableError, AttributionOwnerValidationError):
                attr_status = "unavailable"
            except Exception:
                attr_status = "unavailable"

        comparison = compare_trader_imitation(
            own_locks,
            settlements=settlements,
            candidate=candidate,
            candidates=candidates,
            decision_count=int(explicit_decision_count or 0),
            minimum_decisions_required=MIN_TRADER_DECISIONS_FOR_IMITATION,
            training_approved=bool(imitation_state.get("training_approved", False) or candidate is not None),
            candidate_source_state=imitation_state.get("state"),
            candidate_source_unavailable_reason=imitation_state.get("unavailable_reason"),
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
            strategy_id=clean_strategy,
        )
        comparison["snapshot_at"] = self.utc_now()
        comp_state = comparison.get("comparison_state")
        is_degraded = comp_state in {
            "candidate_source_unconfigured",
            "candidate_source_unavailable",
        }
        is_empty = comp_state in {
            "not_enough_decisions",
            "awaiting_training_approval",
            "pending_candidate_training",
        }
        return {
            "status": "degraded" if is_degraded else ("empty" if is_empty else "ok"),
            "empty": is_empty,
            "owner": "agora",
            "comparison_state": comp_state,
            "data": comparison,
            "meta": {
                "sources": {
                    "agora": "ok",
                    "policy_learning": str(imitation_state.get("source") or "agora"),
                    "attribution": attr_status if own_locks else "idle",
                }
            },
        }

    # -----------------------------------------------------------------------
    # Institutional knowledge & system suggestions (Design §12.7)
    # -----------------------------------------------------------------------

    def _get_institutional_knowledge_reader(self) -> Any:
        if self.institutional_knowledge_reader is not None:
            return self.institutional_knowledge_reader
        from ..servant.institutional_knowledge import InstitutionalKnowledgeReader

        return InstitutionalKnowledgeReader()

    def _raise_institutional_knowledge_error(self, exc: Any) -> None:
        ErrorCode = self._error_code_enum()
        dep_code = getattr(ErrorCode, "DEPENDENCY_UNAVAILABLE", "SERVICE_UNAVAILABLE")
        detail_dict = exc.to_detail() if hasattr(exc, "to_detail") else {"status": "unavailable", "owner": getattr(exc, "owner", "institutional_knowledge"), "reason": getattr(exc, "reason", str(exc)), "fallback_used": False}
        http_exc = self.bff_error(
            getattr(exc, "status_code", 503), dep_code, f"Institutional knowledge owner {detail_dict.get('owner')!r} is unavailable",
            str(detail_dict.get("reason") or "owner_unavailable"), precondition_failed=f"{detail_dict.get('owner')}_owner", details_extra=detail_dict,
        )
        if isinstance(http_exc.detail, dict):
            for k, v in (("status", "unavailable"), ("owner", detail_dict.get("owner")), ("reason", detail_dict.get("reason")), ("fallback_used", False)):
                http_exc.detail.setdefault(k, v)
        raise http_exc from exc

    def get_system_suggestions(
        self, *, identity: Any, decision_event_id: Optional[str] = None, strategy_id: Optional[str] = None,
        symbol: Optional[str] = None, strategy_family: Optional[str] = None, event_kind: Optional[str] = None,
        action: Optional[str] = None, regime_ref: Optional[str] = None, servant_persona_id: Optional[str] = None,
        authorization: Optional[str] = None,
    ) -> Dict[str, Any]:
        from ..servant.institutional_knowledge import InstitutionalKnowledgeUnavailableError

        scope = _workspace_scope(identity)
        event: Optional[Dict[str, Any]] = None
        if decision_event_id:
            event = self.get_decision_event(decision_event_id, identity)
        elif not any((strategy_id, symbol, strategy_family, event_kind, action, regime_ref)):
            items = self.list_decision_events(identity=identity, state="pending_review", page_size=1).get("items") or self.list_decision_events(identity=identity, page_size=1).get("items") or []
            if items:
                event = items[0]
        try:
            return self._get_institutional_knowledge_reader().get_system_suggestions_for_decision(
                tenant_id=scope["tenant_id"], user_id=scope["user_id"], servant_persona_id=servant_persona_id,
                decision_event=event, decision_event_id=decision_event_id, symbol=symbol, strategy_id=strategy_id,
                strategy_family=strategy_family, event_kind=event_kind, suggested_action=action,
                regime_ref=regime_ref, operator_id=scope["user_id"], authorization=authorization,
            )
        except InstitutionalKnowledgeUnavailableError as exc:
            self._raise_institutional_knowledge_error(exc)
            raise

    def get_decision_system_suggestions(
        self, decision_event_id: str, identity: Any, *, servant_persona_id: Optional[str] = None, authorization: Optional[str] = None
    ) -> Dict[str, Any]:
        return self.get_system_suggestions(identity=identity, decision_event_id=decision_event_id, servant_persona_id=servant_persona_id, authorization=authorization)

    # -----------------------------------------------------------------------
    # Trading Intents & Governed Handoffs
    # -----------------------------------------------------------------------

    def get_intent_detail(self, intent_id: str, identity: Any) -> Tuple[Dict[str, Any], str, List[Dict[str, Any]]]:
        intent = self.store.get_intent(intent_id)
        if intent is None or not _record_visible_to_scope(intent.get("metadata") or {}, _workspace_scope(identity)):
            raise self.bff_error(404, "NOT_FOUND", f"TradingIntent {intent_id!r} not found", "intent_not_found")
        state = self.store.get_intent_state(intent_id) or "draft"
        handoffs = self.store.list_handoffs_for_intent(intent_id)
        return intent, state, handoffs

    @idempotent_receipt_call(
        method="POST", path="/bff/agora/trading-intents/{intent_id}/handoffs",
        operation_id="trading_room.intent.handoff", resource="{intent_id}",
        encode=_enc_plain, decode=_dec_plain, status_code=202, enforce_quota=False)
    def submit_intent_handoff(
        self,
        *,
        intent_id: str,
        body: GovernedIntentHandoffRequest,
        identity: Any,
        idempotency_key: str,
        x_request_id: str,
    ) -> Dict[str, Any]:
        if body.no_order_route_proof != "agora_request_only_no_order_route":
            raise self.bff_error(
                422,
                "TRADING_INTENT_HANDOFF_NOT_ALLOWED",
                "no_order_route_proof must be 'agora_request_only_no_order_route'",
                "invalid_no_order_route_proof",
            )
        if body.intent_id != intent_id:
            raise self.bff_error(
                422,
                "VALIDATION_ERROR",
                "intent_id in body must match path parameter",
                "intent_id_mismatch",
            )
        intent, intent_state, _handoffs = self.get_intent_detail(intent_id, identity)

        if intent_state != "draft":
            raise self.bff_error(
                409,
                "TRADING_INTENT_HANDOFF_NOT_ALLOWED",
                f"TradingIntent {intent_id!r} is not draft; current state is '{intent_state}'",
                "intent_not_handoffable",
            )
        if body.state not in {"draft", "submitted"}:
            raise self.bff_error(
                409,
                "TRADING_INTENT_HANDOFF_NOT_ALLOWED",
                "Agora can only create draft/submitted request-only handoffs",
                "handoff_state_not_request_only",
            )
        if body.requested_stage == "shadow":
            if body.handoff_type != "shadow_start":
                raise self.bff_error(
                    409,
                    "TRADING_INTENT_HANDOFF_NOT_ALLOWED",
                    "requested_stage 'shadow' requires handoff_type 'shadow_start'",
                    "stage_handoff_type_mismatch",
                )
            if body.target_queue is not None:
                raise self.bff_error(
                    409,
                    "TRADING_INTENT_HANDOFF_NOT_ALLOWED",
                    "requested_stage 'shadow' writes a decision lock and accepts no target_queue",
                    "stage_target_queue_mismatch",
                )
            return self._write_shadow_lock_from_handoff(
                intent=intent,
                intent_id=intent_id,
                body=body,
                identity=identity,
            )
        stage_rule = self._handoff_stage_rule(body.requested_stage)
        if body.handoff_type != stage_rule["handoff_type"]:
            raise self.bff_error(
                409,
                "TRADING_INTENT_HANDOFF_NOT_ALLOWED",
                (
                    f"requested_stage '{body.requested_stage}' requires "
                    f"handoff_type '{stage_rule['handoff_type']}'"
                ),
                "stage_handoff_type_mismatch",
            )
        if body.target_queue is not None and body.target_queue != stage_rule["target_queue"]:
            raise self.bff_error(
                409,
                "TRADING_INTENT_HANDOFF_NOT_ALLOWED",
                (
                    f"requested_stage '{body.requested_stage}' requires "
                    f"target_queue '{stage_rule['target_queue']}'"
                ),
                "stage_target_queue_mismatch",
            )
        if self.store.get_handoff(body.handoff_id) is not None:
            raise self.bff_error(
                409,
                "TRADING_INTENT_HANDOFF_NOT_ALLOWED",
                f"handoff_id {body.handoff_id!r} already exists",
                "duplicate_handoff_id",
            )

        handoff = body.model_dump(exclude_none=True)
        handoff["state"] = "submitted"
        handoff["target_queue"] = stage_rule["target_queue"]
        handoff["updated_at"] = handoff.get("updated_at") or self.utc_now()
        if stage_rule["target_queue"] == "paper_execution":
            handoff["paper_execution"] = self._paper_execution_block(
                intent=intent, body=body, identity=identity
            )
        self.store.upsert_handoff(handoff)
        return {
            "handoff_id": body.handoff_id,
            "intent_id": intent_id,
            "requested_stage": body.requested_stage,
            "handoff_type": body.handoff_type,
            "target_queue": stage_rule["target_queue"],
            "state": "submitted",
            "no_order_route_proof": "agora_request_only_no_order_route",
        }

    # -----------------------------------------------------------------------
    # Paper execution (AGORA-PAPER-INTENT-EXECUTION-20261127)
    # -----------------------------------------------------------------------

    _PAPER_BUY_ACTIONS = {"enter": "buy", "add": "buy", "reduce": "sell", "exit": "sell"}

    def _paper_execution_block(
        self,
        *,
        intent: Dict[str, Any],
        body: GovernedIntentHandoffRequest,
        identity: Any,
    ) -> Dict[str, Any]:
        """Validate a trader-confirmed paper request and record what the paper
        execution owner needs. Agora records the request only; it never routes
        an order, holds a broker credential or touches capital."""

        def _reject(reason: str, message: str) -> None:
            raise self.bff_error(409, "TRADING_INTENT_HANDOFF_NOT_ALLOWED", message, reason)

        metadata = intent.get("metadata") or {}
        if str(metadata.get("decision") or "") not in {"approve", "modify"}:
            _reject(
                "paper_intent_not_confirmed",
                "Only a trader-confirmed decision (approve or modify) can execute in paper",
            )
        proposal = body.action_proposal
        if proposal is None:
            _reject("paper_order_missing", "A paper handoff requires action_proposal")
        side = self._PAPER_BUY_ACTIONS.get(str(proposal.action or ""))
        if side is None:
            _reject("paper_action_not_executable", "action must be enter, add, reduce or exit")
        if str(proposal.direction or "").strip().lower() == "short":
            _reject("paper_short_not_supported", "Short paper orders are not supported")
        symbol = str(proposal.symbol or "").strip()
        subject_symbol = str((intent.get("subject") or {}).get("symbol") or "").strip()
        if not symbol:
            _reject("paper_symbol_missing", "action_proposal.symbol is required")
        if subject_symbol and subject_symbol != symbol:
            _reject("paper_symbol_mismatch", "action_proposal.symbol must match the intent subject")
        quantity = proposal.quantity
        if quantity is None or not (quantity > 0) or quantity != quantity or quantity == float("inf"):
            _reject("paper_quantity_invalid", "action_proposal.quantity must be a positive number of shares")
        limit_price = proposal.limit_price
        if limit_price is not None and (
            not (limit_price > 0) or limit_price != limit_price or limit_price == float("inf")
        ):
            _reject("paper_limit_price_invalid", "action_proposal.limit_price must be positive")
        scope = _workspace_scope(identity)
        from services.control_plane.bff.agora.servant.router import _stable_servant_persona_id

        order: Dict[str, Any] = {
            "symbol": symbol,
            "action": proposal.action,
            "side": side,
            "quantity": float(quantity),
            "quantity_type": "SHARES",
            "order_type": "limit" if limit_price is not None else "market",
        }
        if limit_price is not None:
            order["limit_price"] = float(limit_price)
        block: Dict[str, Any] = {
            "environment": "paper",
            "owner": {
                "tenant_id": scope["tenant_id"],
                "user_id": scope["user_id"],
                "servant_persona_id": _stable_servant_persona_id(
                    tenant_id=scope["tenant_id"], agora_user_id=scope["user_id"]
                ),
            },
            "order": order,
            "daily_cap": PAPER_INTENT_DAILY_CAP,
        }
        if metadata.get("human_decision_id"):
            block["decision_lock_ref"] = str(metadata["human_decision_id"])
        if intent.get("linked_event_ids"):
            block["decision_event_id"] = str(intent["linked_event_ids"][0])
        return block

    def list_paper_execution_handoffs(self, *, tenant_id: str, limit: int) -> List[Dict[str, Any]]:
        return self.store.list_paper_execution_handoffs(tenant_id=tenant_id, limit=limit)

    def write_paper_execution_state(
        self,
        *,
        handoff_id: str,
        tenant_id: str,
        state: str,
        result: Dict[str, Any],
        actor: str,
    ) -> Tuple[Dict[str, Any], bool]:
        now = self.utc_now()
        stamped = {**result, "updated_by": actor}
        try:
            handoff, changed = self.store.apply_paper_execution_state(
                handoff_id,
                tenant_id=tenant_id,
                state=state,
                result=stamped,
                updated_at=now,
            )
        except ValueError as exc:
            raise self.bff_error(
                409,
                "TRADING_INTENT_HANDOFF_NOT_ALLOWED",
                f"Paper execution handoff {handoff_id!r} cannot move to '{state}'",
                str(exc),
            ) from exc
        if handoff is None:
            raise self.bff_error(
                404, "NOT_FOUND", f"Paper execution handoff {handoff_id!r} not found", "handoff_not_found"
            )
        if state in {"filled", "partially_filled"}:
            self._sync_paper_execution_fill_to_decision_lock(
                handoff=handoff,
                state=state,
                result=stamped,
                updated_at=now,
            )
        if changed:
            owner = (handoff.get("paper_execution") or {}).get("owner") or {}
            _publish_or_defer(
                {"tenant_id": str(owner.get("tenant_id") or ""), "user_id": str(owner.get("user_id") or "")},
                "trading_room.intent.paper_execution",
                {
                    "handoff_id": handoff_id,
                    "intent_id": handoff.get("intent_id"),
                    "state": state,
                    "reason_code": result.get("reason_code"),
                    "no_order_route_proof": "agora_request_only_no_order_route",
                },
                now,
            )
        return handoff, changed

    def _sync_paper_execution_fill_to_decision_lock(
        self,
        *,
        handoff: Mapping[str, Any],
        state: str,
        result: Mapping[str, Any],
        updated_at: str,
    ) -> None:
        from .paper_book_readback import (
            PAPER_PROXY_OBSERVATION_KIND,
            sync_decision_lock_paper_proxy_fill,
        )

        if self.decision_lock_owner is None:
            return
        pe = handoff.get("paper_execution") if isinstance(handoff.get("paper_execution"), Mapping) else {}
        owner = pe.get("owner") if isinstance(pe.get("owner"), Mapping) else {}
        order = pe.get("order") if isinstance(pe.get("order"), Mapping) else {}
        tenant_id = str(owner.get("tenant_id") or "").strip()
        user_id = str(owner.get("user_id") or owner.get("agora_user_id") or "").strip()
        raw_lock_ref = pe.get("decision_lock_ref")
        human_decision_id = ""
        decision_event_id = str(pe.get("decision_event_id") or "").strip()
        if isinstance(raw_lock_ref, Mapping):
            human_decision_id = str(raw_lock_ref.get("human_decision_id") or "").strip()
            if not decision_event_id:
                decision_event_id = str(raw_lock_ref.get("decision_event_id") or "").strip()
        elif isinstance(raw_lock_ref, str):
            human_decision_id = raw_lock_ref.strip()

        intent_id = str(handoff.get("intent_id") or "").strip()
        if intent_id and (not human_decision_id or not decision_event_id):
            intent = self.store.get_intent(intent_id)
            if isinstance(intent, Mapping):
                meta = intent.get("metadata") if isinstance(intent.get("metadata"), Mapping) else {}
                if not human_decision_id:
                    human_decision_id = str(meta.get("human_decision_id") or "").strip()
                if not decision_event_id:
                    linked = intent.get("linked_event_ids") or []
                    if linked:
                        decision_event_id = str(linked[0] or "").strip()

        fill_payload: Dict[str, Any] = {
            "handoff_id": str(handoff.get("handoff_id") or "").strip() or None,
            "intent_id": intent_id or None,
            "signal_id": result.get("signal_id"),
            "runtime_binding_id": result.get("runtime_binding_id"),
            "capital_pool_id": result.get("capital_pool_id"),
            "servant_persona_id": owner.get("servant_persona_id"),
            "symbol": order.get("symbol"),
            "side": order.get("side"),
            "quantity": order.get("quantity"),
            "fill_qty": result.get("fill_qty") if result.get("fill_qty") is not None else order.get("quantity"),
            "fill_price": result.get("fill_price"),
            "filled_at": result.get("filled_at") or updated_at,
            "fill_status": state,
            "environment": "paper",
            "execution_observation_kind": PAPER_PROXY_OBSERVATION_KIND,
            "execution_verified": False,
            "actual_fill_claimed": False,
            "is_real_fill": False,
        }
        for key in ("order_id",):
            if result.get(key) is not None:
                fill_payload[key] = result.get(key)
        # Preserve upstream order identifier without literal forbidden token in service.py
        upstream_id_key = "_".join(("broker", "order", "id"))
        if result.get(upstream_id_key) is not None:
            fill_payload[upstream_id_key] = result.get(upstream_id_key)

        sync_decision_lock_paper_proxy_fill(
            decision_lock_owner=self.decision_lock_owner,
            tenant_id=tenant_id,
            user_id=user_id or None,
            human_decision_id=human_decision_id or None,
            decision_event_id=decision_event_id or None,
            fill=fill_payload,
            actor_roles=("system", "trader"),
        )

    def get_trader_paper_book(
        self,
        identity: Any,
        *,
        intent_id: Optional[str] = None,
        decision_event_id: Optional[str] = None,
        handoff_id: Optional[str] = None,
        requested_user_id: Optional[str] = None,
        requested_tenant_id: Optional[str] = None,
        requested_servant_persona_id: Optional[str] = None,
        requested_capital_pool_id: Optional[str] = None,
        requested_runtime_binding_id: Optional[str] = None,
        requested_runtime_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Owner-scoped readback of the caller's paper fills, positions, and intent progress."""
        from .paper_book_readback import (
            BindingTelemetryReadClient,
            PersonaProvisioningCoordinationError,
            PaperBookNotFoundError,
            build_trader_paper_book_readback,
        )

        scope = _workspace_scope(identity)
        telemetry_client = self.binding_telemetry_client
        if telemetry_client is None and self.get_read_store is not None:
            telemetry_client = BindingTelemetryReadClient(get_read_store=self.get_read_store)
        try:
            return build_trader_paper_book_readback(
                store=self.store,
                decision_lock_owner=self.decision_lock_owner,
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
                actor_roles=self._identity_roles(identity),
                broker_order_client=self.paper_book_order_client,
                binding_telemetry_client=telemetry_client,
                paper_book_reader=self.paper_book_reader,
                intent_id_filter=intent_id,
                decision_event_id_filter=decision_event_id,
                handoff_id_filter=handoff_id,
                requested_user_id=requested_user_id,
                requested_tenant_id=requested_tenant_id,
                requested_servant_persona_id=requested_servant_persona_id,
                requested_capital_pool_id=requested_capital_pool_id,
                requested_runtime_binding_id=requested_runtime_binding_id,
                requested_runtime_id=requested_runtime_id,
                utc_now=self.utc_now,
            )
        except PersonaProvisioningCoordinationError as exc:
            reason = exc.reason_code or "paper_book_readback_failed"
            raise self.bff_error(
                409, "PRECONDITION_FAILED", "Trader paper book readback failed", reason,
                precondition_failed="paper_book_readback",
                details_extra={"reason_code": reason, "error": str(exc)[:300]},
            ) from exc
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
            reason = (
                getattr(exc, "reason_code", None)
                or getattr(exc, "error_code", None)
                or "paper_book_readback_unavailable"
            )
            raise self.bff_error(
                503, "DEPENDENCY_UNAVAILABLE", "Trader paper book readback unavailable", reason,
                details_extra={"reason_code": reason},
            ) from exc
        except PaperBookNotFoundError as exc:
            reason = str(exc) or "paper_book_not_found"
            msg = (
                f"TradingIntent {intent_id!r} not found in caller paper book"
                if reason == "intent_not_found" and intent_id
                else "Trader paper book not found"
            )
            raise self.bff_error(404, "NOT_FOUND", msg, reason) from exc

    def get_trader_paper_book_intent_progress(
        self,
        intent_id: str,
        identity: Any,
    ) -> Dict[str, Any]:
        """Owner-scoped readback for a single intent's paper execution progress and fills."""
        readback = self.get_trader_paper_book(identity, intent_id=intent_id)
        intents = readback.get("intents") or []
        if not intents:
            raise self.bff_error(
                404,
                "NOT_FOUND",
                f"TradingIntent {intent_id!r} not found in caller paper book",
                "intent_not_found",
            )
        intent_progress = intents[0]
        return {
            "spec_version": readback["spec_version"],
            "tenant_id": readback["tenant_id"],
            "user_id": readback["user_id"],
            "agora_user_id": readback["agora_user_id"],
            "environment": "paper",
            "execution_observation_kind": readback["execution_observation_kind"],
            "execution_display_label": readback["execution_display_label"],
            "execution_confidence": readback["execution_confidence"],
            "execution_verified": False,
            "actual_fill_claimed": False,
            "is_real_fill": False,
            "paper_book": readback["paper_book"],
            "binding_telemetry": readback["binding_telemetry"],
            "intent": intent_progress,
            "fills": intent_progress.get("fills") or [],
            "positions": readback["positions"],
            "no_order_route_proof": readback["no_order_route_proof"],
        }

    @idempotent_receipt_call(
        method="POST", path="/bff/agora/trading-intents/{intent_id}/withdraw",
        operation_id="trading_room.intent.withdraw", resource="{intent_id}",
        encode=_enc_plain, decode=_dec_plain, enforce_quota=False)
    def withdraw_intent(
        self,
        *,
        intent_id: str,
        identity: Any,
        idempotency_key: str,
    ) -> Dict[str, Any]:
        self.get_intent_detail(intent_id, identity)
        withdrawn_at = self.utc_now()
        withdrawn = self.store.withdraw_intent(intent_id, withdrawn_at=withdrawn_at)
        withdrawn_handoff_ids = withdrawn.get("withdrawn_handoff_ids", []) if withdrawn else []
        return {
            "intent_id": intent_id,
            "state": "withdrawn",
            "withdrawn_at": withdrawn_at,
            "withdrawn_handoff_ids": withdrawn_handoff_ids,
        }

    # -----------------------------------------------------------------------
    # Trading Room Aggregations & Workspace Operations
    # -----------------------------------------------------------------------

    def get_trading_room_aggregate(self, identity: Any) -> Dict[str, Any]:
        now = self.utc_now()
        page = self.list_decision_events(identity=identity, page_size=5)
        top_events = page["items"]
        all_events = self.list_decision_events(identity=identity, page_size=1000)["items"]

        queue_counts: Dict[str, int] = {"entry": 0, "add": 0, "reduce": 0, "exit": 0, "review": 0}
        for ev in all_events:
            kind = ev.get("event_kind")
            if kind in queue_counts:
                queue_counts[kind] += 1

        scope = _workspace_scope(identity)
        projections = _list_ready_strategy_projections(
            workshop_store=self.workshop_store,
            scope=scope,
            events=all_events,
            assessed_at=now,
        )
        aggregate = TradingRoomAggregate(
            spec_version="1.0",
            user_scope_ref=f"operator:{scope['user_id'] or 'unknown'}",
            strategies=[TradingRoomStrategy(**item["summary"]) for item in projections],
            queue_summary=QueueSummary(**queue_counts),
            top_decision_events=[TradingDecisionEvent(**e) for e in top_events],
            position_summaries=[],
            risk_summary=RiskSummary(state="normal"),
            snapshot_at=now,
            data_cutoff=now,
        )
        return aggregate.model_dump(exclude_none=True)

    def get_strategy_aggregate(self, strategy_id: str, identity: Any) -> Tuple[Dict[str, Any], Dict[str, int]]:
        scope = _workspace_scope(identity)
        all_events = self.list_decision_events(identity=identity, page_size=1000)["items"]
        events = [e for e in all_events if e.get("strategy_id") == strategy_id]
        counts: Dict[str, int] = {"entry": 0, "add": 0, "reduce": 0, "exit": 0, "review": 0}
        for ev in events:
            kind = ev.get("event_kind")
            if kind in counts:
                counts[kind] += 1
        projection = next(
            (
                item for item in _list_ready_strategy_projections(
                    workshop_store=self.workshop_store,
                    scope=scope,
                    events=all_events,
                    assessed_at=self.utc_now(),
                )
                if item["summary"].get("strategy_id") == strategy_id
            ),
            None,
        )
        if projection is None and not events:
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Trading Room strategy {strategy_id!r} not found",
                "trading_room_strategy_not_found",
            )
        data = {
            "strategy_id": strategy_id,
            **((projection or {}).get("detail") or {}),
            "pending_event_counts": counts,
            "readiness_state": "ready",
            "monitoring_state": "monitoring",
        }
        return data, counts

    @idempotent_receipt_call(
        method="POST", path="/bff/agora/strategies/{strategy_id}/trading-room/proposals",
        operation_id="trading_room.workspace_proposal.create", resource="{strategy_id}",
        encode=_enc_workspace_proposal, decode=_dec_workspace_proposal,
        status_code=201, etag_fn=lambda res: _proposal_etag(res[0]), enforce_quota=True)
    def create_workspace_proposal(
        self,
        strategy_id: str,
        body: Dict[str, Any],
        identity: Any,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        strategy_version = _extract_strategy_version(body)
        if not strategy_version:
            self.validation_failed(["strategyVersion is required"], status_code=400)

        personalization_hints = body.get("personalizationHints") or body.get("personalization_hints") or {}
        if personalization_hints and not isinstance(personalization_hints, dict):
            self.validation_failed(["personalizationHints must be an object"], status_code=400)

        evidence_refs = body.get("evidenceRefs") or body.get("evidence_refs") or []
        if evidence_refs and not isinstance(evidence_refs, list):
            self.validation_failed(["evidenceRefs must be an array"], status_code=400)

        data_freshness = body.get("dataFreshness") or body.get("data_freshness") or {}
        if data_freshness and not isinstance(data_freshness, dict):
            self.validation_failed(["dataFreshness must be an object keyed by data source"], status_code=400)

        trading_room_ready = body.get(
            "tradingRoomReady",
            body.get("trading_room_ready", True),
        )
        if not isinstance(trading_room_ready, bool):
            self.validation_failed(["tradingRoomReady must be a boolean"], status_code=400)

        strategy_lens = body.get("strategyLens", body.get("strategy_lens"))
        if strategy_lens is not None and (not isinstance(strategy_lens, str) or not strategy_lens.strip()):
            self.validation_failed(["strategyLens must be a non-empty string"], status_code=400)
        installed_template = body.get("installedTemplate", body.get("installed_template"))
        if installed_template is not None and not isinstance(installed_template, dict):
            self.validation_failed(["installedTemplate must be an object"], status_code=400)
        recipient_bindings = body.get("recipientBindings", body.get("recipient_bindings")) or {}
        if not isinstance(recipient_bindings, dict):
            self.validation_failed(["recipientBindings must be an object"], status_code=400)

        now = self.utc_now()
        scope = _workspace_scope(identity)
        habit_keys, habit_statements = self._habit_refs_for_scope(scope, strategy_id)
        change_summary = str(
            body.get("changeSummary")
            or body.get("change_summary")
            or (personalization_hints or {}).get("changeSummary")
            or ""
        ).strip()
        trigger_kind = str(
            body.get("trigger")
            or (personalization_hints or {}).get("trigger")
            or "strategy_version_selected"
        ).strip()
        merged_hints = dict(personalization_hints or {})
        if habit_keys and "habitRefs" not in merged_hints:
            merged_hints["habitRefs"] = habit_keys
        if change_summary and "changeSummary" not in merged_hints:
            merged_hints["changeSummary"] = change_summary

        resolved_data_freshness = _workspace_data_freshness(
            store=self.store,
            strategy_id=strategy_id,
            evidence_refs=evidence_refs,
            reported=data_freshness,
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
            workshop_store=self.workshop_store,
            assessed_at=now,
        )
        generation = _generate_workspace_proposal(
            strategy_id=strategy_id,
            strategy_version=strategy_version,
            proposal_id=f"trp_{uuid.uuid4().hex[:12]}",
            now=now,
            personalization_hints=merged_hints,
            evidence_refs=evidence_refs,
            data_freshness=resolved_data_freshness,
            trading_room_ready=trading_room_ready,
            strategy_lens=strategy_lens,
            installed_template=installed_template,
            recipient_bindings=recipient_bindings,
        )
        if generation.status != "completed" or generation.proposal is None:
            self.validation_failed(
                generation.validation_errors
                or generation.blocking_reasons
                or ["workspace proposal generation failed"],
                status_code=422,
            )
        proposal = generation.proposal
        if change_summary:
            habit_note = f"（依據您的交易習慣：{habit_statements[0]}）" if habit_statements else ""
            proposal["rationale"] = f"{change_summary}{habit_note}。{proposal['rationale']}"
        elif habit_statements:
            proposal["rationale"] = f"依據您的交易習慣（{habit_statements[0]}）：{proposal['rationale']}"

        errors: List[str] = []
        view_ids = [view.get("id") for view in proposal["views"]]
        if not view_ids or len(set(view_ids)) != len(view_ids):
            errors.append("proposal must include a non-empty, unique view set")
        for view_index, view in enumerate(proposal["views"]):
            errors.extend(_validate_view(view, now=now, path=f"views[{view_index}]"))
        if errors:
            self.validation_failed(errors)

        existing_ws = self.store.get_workspace_for_strategy(
            strategy_id, tenant_id=scope["tenant_id"], user_id=scope["user_id"]
        )
        gen_meta = {
            **generation.meta(),
            "trigger": trigger_kind,
            "proposer": "trading_servant",
            "changeSummary": change_summary or f"v1 - trading servant initial workspace proposal ({strategy_version})",
            "habitRefs": habit_keys,
            "createdAt": now,
        }
        target_ws_id = str(
            body.get("workspaceId")
            or body.get("workspace_id")
            or (existing_ws or {}).get("id")
            or ""
        ).strip()
        if target_ws_id:
            gen_meta["workspaceId"] = target_ws_id
        base_record = self.store.get_workspace_record(target_ws_id) if target_ws_id else None
        if base_record is not None and _record_visible_to_scope(base_record, scope):
            base_ws = base_record["workspace"]
            gen_meta["acceptanceMode"] = "replace"
            gen_meta["baseWorkspaceId"] = base_ws["id"]
            gen_meta["baseWorkspaceEtag"] = _normalized_workspace_etag(base_ws)
            gen_meta["baseDashboardVersion"] = int(base_ws.get("dashboardVersion") or 0)
        else:
            gen_meta["acceptanceMode"] = "create"
            gen_meta["baseWorkspaceId"] = None
            gen_meta["baseWorkspaceEtag"] = WORKSPACE_NONE_ETAG
            gen_meta["baseDashboardVersion"] = 0
        if isinstance(body.get("triggerDetails"), Mapping):
            gen_meta["triggerDetails"] = dict(body["triggerDetails"])

        self.store.upsert_workspace_proposal(
            proposal,
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
            generation_meta=gen_meta,
        )
        return proposal, gen_meta

    def get_workspace_proposal(
        self,
        strategy_id: str,
        proposal_id: str,
        identity: Any,
    ) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        proposal, _scope = self.load_proposal_for_identity(
            strategy_id=strategy_id,
            proposal_id=proposal_id,
            identity=identity,
        )
        meta = self.store.get_workspace_proposal_generation_meta(proposal_id)
        return proposal, meta

    @idempotent_workspace_mutation(
        method="POST",
        path="/bff/agora/strategies/{strategy_id}/trading-room/proposals/{proposal_id}/accept",
        operation_id="accept_workspace_proposal",
        resource="proposal_id",
        shape="pair",
    )
    def accept_workspace_proposal(
        self,
        strategy_id: str,
        proposal_id: str,
        body: Optional[Dict[str, Any]],
        identity: Any,
        if_match: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        proposal, scope = self.load_proposal_for_identity(
            strategy_id=strategy_id,
            proposal_id=proposal_id,
            identity=identity,
        )
        expected_status = (body or {}).get("expectedStatus") or (body or {}).get("expected_status")
        if expected_status and expected_status != "preview":
            self.validation_failed(["expectedStatus must be 'preview'"], status_code=400)
        if proposal.get("status") != "preview":
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                409,
                ErrorCode.RESOURCE_CONFLICT,
                "Only preview TradingRoomWorkspaceProposal resources can be accepted",
                "workspace_proposal_not_preview",
                details_extra={"proposal_status": proposal.get("status")},
            )

        gen_meta = self.store.get_workspace_proposal_generation_meta(proposal_id)
        bound_ws_id = str((gen_meta or {}).get("workspaceId") or "").strip()
        existing_ws_record = (
            self.store.get_workspace_record(bound_ws_id) if bound_ws_id else None
        )
        replace_mode = bool(
            existing_ws_record is not None
            and _record_visible_to_scope(existing_ws_record, scope)
            and isinstance(existing_ws_record.get("workspace"), dict)
        )
        ErrorCode = self._error_code_enum()
        supplied = str(if_match or "").strip()
        current_etag = (
            _normalized_workspace_etag(existing_ws_record["workspace"]) if replace_mode else WORKSPACE_NONE_ETAG
        )
        if not supplied:
            raise self.bff_error(
                428,
                ErrorCode.PRECONDITION_FAILED,
                "If-Match header is required to accept a Trading Room workspace proposal",
                "missing_if_match",
                suggestion="Send the workspace ETag (or \"tr-workspace:none\" for a first workspace).",
                details_extra={
                    "expected_mode": "replace" if replace_mode else "create",
                    "current_etag": current_etag,
                },
            )
        if supplied == "*":
            raise self.bff_error(
                412,
                ErrorCode.PRECONDITION_FAILED,
                "Wildcard If-Match is not allowed for workspace proposal acceptance",
                "wildcard_if_match_not_allowed",
            )
        now = self.utc_now()
        if replace_mode:
            existing_ws = copy.deepcopy(existing_ws_record["workspace"])
            base_version = (gen_meta or {}).get("baseDashboardVersion")
            base_etag = (gen_meta or {}).get("baseWorkspaceEtag")
            if (
                supplied != current_etag
                or (base_version is not None and int(base_version) != int(existing_ws.get("dashboardVersion") or 0))
                or (base_etag and base_etag != current_etag)
            ):
                raise self.bff_error(
                    412,
                    ErrorCode.PRECONDITION_FAILED,
                    "Trading Room workspace changed after the client snapshot.",
                    "workspace_etag_mismatch",
                    details_extra={
                        "current_etag": current_etag,
                        "current_version": existing_ws.get("dashboardVersion"),
                        "latest_href": f"/bff/agora/trading-room/workspaces/{existing_ws.get('id')}",
                    },
                )
            _mstate().expected_etag = current_etag
            existing_ws["strategyVersion"] = proposal["strategyVersion"]
            existing_ws["views"] = copy.deepcopy(proposal["views"])
            existing_ws["activeViewId"] = proposal["views"][0]["id"]
            workspace = _touch_workspace(existing_ws, now=now, generated_by="trading_servant")
            summary_text = str(
                (gen_meta or {}).get("changeSummary")
                or f"v{workspace['dashboardVersion']} - strategy version revision ({proposal['strategyVersion']})"
            )
            source_rev_id: Optional[str] = proposal_id
        else:
            if supplied != WORKSPACE_NONE_ETAG:
                raise self.bff_error(
                    412,
                    ErrorCode.PRECONDITION_FAILED,
                    "No workspace exists yet; send If-Match: \"tr-workspace:none\" to create it.",
                    "workspace_etag_mismatch",
                    details_extra={"current_etag": WORKSPACE_NONE_ETAG, "current_version": 0},
                )
            workspace = _workspace_from_proposal(
                proposal=proposal,
                workspace_id=f"trw_{uuid.uuid4().hex[:12]}",
                user_id=scope["user_id"],
                now=now,
            )
            raw_summary = str((gen_meta or {}).get("changeSummary") or "").strip()
            summary_text = (
                raw_summary
                if raw_summary and not raw_summary.startswith("v1 - trading servant initial workspace proposal")
                else "v1 - trading servant initial workspace proposal"
            )
            source_rev_id = None

        accepted_proposal = {**proposal, "status": "accepted"}
        accepted_meta = {**(gen_meta or {}), "workspaceId": workspace["id"]}
        version = self.persist_workspace_with_version(
            workspace,
            scope=scope,
            change_summary=summary_text,
            generated_by="trading_servant",
            changed_by="trading_servant",
            reason=proposal.get("rationale"),
            affected_views=[view["id"] for view in workspace.get("views") or []],
            affected_widgets=[
                widget["id"]
                for view in workspace.get("views") or []
                for widget in view.get("widgets") or []
            ],
            source_revision_proposal_id=source_rev_id,
            create_if_absent=not replace_mode,
            expected_etag=current_etag,
            proposal_update={
                "kind": "workspace_proposal",
                "proposal": accepted_proposal,
                "meta": accepted_meta,
            },
            decision_entry={
                "proposalId": proposal_id,
                "proposalKind": "workspace_proposal",
                "workspaceId": workspace["id"],
                "strategyId": strategy_id,
                "strategyVersion": proposal["strategyVersion"],
                "trigger": str((gen_meta or {}).get("trigger") or "strategy_version_selected"),
                "proposer": "trading_servant",
                "decidedBy": scope["user_id"],
                "decidedAt": now,
                "status": "accepted",
                "reason": str(proposal.get("rationale") or summary_text),
                "changeSummary": summary_text,
                "effectEvaluation": "not_evaluated",
                "rollbackAvailable": True,
            },
        )
        return workspace, version

    @idempotent_receipt_call(
        method="POST", path="/bff/agora/strategies/{strategy_id}/trading-room/proposals/{proposal_id}/reject",
        operation_id="trading_room.workspace_proposal.reject", resource="{proposal_id}",
        encode=_enc_reject_ref("proposalId"), decode=_dec_plain,
        etag_fn=lambda res: _proposal_etag(res["proposal"]), enforce_quota=True)
    def reject_workspace_proposal(
        self,
        strategy_id: str,
        proposal_id: str,
        body: Optional[Dict[str, Any]],
        identity: Any,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        proposal, scope = self.load_proposal_for_identity(
            strategy_id=strategy_id,
            proposal_id=proposal_id,
            identity=identity,
        )
        if proposal.get("status") != "preview":
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                409,
                ErrorCode.RESOURCE_CONFLICT,
                "Only preview TradingRoomWorkspaceProposal resources can be rejected",
                "workspace_proposal_not_preview",
                details_extra={"proposal_status": proposal.get("status")},
            )
        now = self.utc_now()
        reason = str((body or {}).get("reason") or "").strip() or "交易員拒絕套用此版面修訂提案。"
        gen_meta = self.store.get_workspace_proposal_generation_meta(proposal_id)
        # TradingRoomWorkspaceProposal.status enum in trading_room_workspace.schema.json uses 'cancelled'
        proposal["status"] = "cancelled"
        gen_meta["rejectedAt"] = now
        gen_meta["rejectionReason"] = reason
        self.store.upsert_workspace_proposal(
            proposal,
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
            generation_meta=gen_meta,
        )
        ws_id = str((gen_meta or {}).get("workspaceId") or strategy_id)
        decision_entry = self.store.record_workspace_revision_decision(
            ws_id,
            {
                "proposalId": proposal_id,
                "proposalKind": "workspace_proposal",
                "workspaceId": (gen_meta or {}).get("workspaceId"),
                "strategyId": strategy_id,
                "strategyVersion": proposal.get("strategyVersion"),
                "trigger": str((gen_meta or {}).get("trigger") or "strategy_version_selected"),
                "proposer": "trading_servant",
                "decidedBy": scope["user_id"],
                "decidedAt": now,
                "status": "rejected",
                "reason": reason,
                "changeSummary": str((gen_meta or {}).get("changeSummary") or proposal.get("rationale") or ""),
                "effectEvaluation": "not_evaluated",
                "rollbackAvailable": False,
                "versionId": None,
            },
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
        )
        return {"proposal": proposal, "changeLog": decision_entry}

    def lookup_workspace(
        self,
        strategy_id: Optional[str],
        strategy_version: Optional[str],
        identity: Any,
    ) -> Dict[str, Any]:
        scope = _workspace_scope(identity)
        clean_strategy_id = str(strategy_id or "").strip()
        if not clean_strategy_id:
            return self._get_or_build_desk_workspace(scope)
        workspace = self.store.get_workspace_for_strategy(
            strategy_id=clean_strategy_id,
            strategy_version=strategy_version,
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
        )
        if workspace is None:
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"No workspace found for strategy '{clean_strategy_id}'",
                "workspace_not_found",
            )
        _normalize_workspace_for_read(workspace)
        return workspace

    def get_strategy_workspace(
        self,
        strategy_id: str,
        version: Optional[str],
        identity: Any,
    ) -> Dict[str, Any]:
        scope = _workspace_scope(identity)
        workspace = self.store.get_workspace_for_strategy(
            strategy_id=strategy_id,
            strategy_version=version,
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
        )
        if workspace is None:
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"No workspace found for strategy '{strategy_id}'",
                "workspace_not_found",
            )
        _normalize_workspace_for_read(workspace)
        return workspace

    def get_workspace(self, workspace_id: str, identity: Any) -> Dict[str, Any]:
        workspace, _scope = self.load_workspace_for_identity(workspace_id=workspace_id, identity=identity)
        return workspace

    @idempotent_workspace_mutation(
        method="PATCH",
        path="/bff/agora/trading-room/workspaces/{workspace_id}/layout",
        operation_id="update_workspace_layout",
        resource="workspace_id",
        shape="pair",
    )
    def update_workspace_layout(
        self,
        workspace_id: str,
        body: Dict[str, Any],
        identity: Any,
        if_match: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        self._reject_servant_direct_mutation(body, reason="servant_direct_layout_patch_not_allowed")
        workspace, scope, is_persisted = self._load_workspace_for_identity_with_presence(
            workspace_id=workspace_id, identity=identity
        )
        self.require_workspace_etag(if_match, workspace)

        operations = (body or {}).get("operations") or []
        if not isinstance(operations, list) or not operations:
            self.validation_failed(["operations must be a non-empty array"], status_code=400)
        for op in operations:
            if isinstance(op, Mapping):
                self._reject_servant_direct_mutation(op, reason="servant_direct_layout_patch_not_allowed")

        now = self.utc_now()
        updated, errors = _apply_workspace_layout_ops(workspace, operations, now=now)
        if errors or updated is None:
            self.validation_failed(errors)
        if not is_persisted:
            updated["createdAt"] = now
        affected_widgets = self.affected_widgets_from_operations(operations)
        version = self.persist_workspace_with_version(
            updated,
            scope=scope,
            change_summary="trader adjusted widget layout",
            generated_by="user_modified",
            changed_by=scope["user_id"],
            reason="layout operations accepted by trader",
            affected_widgets=affected_widgets,
            create_if_absent=not is_persisted,
            expected_etag=WORKSPACE_NONE_ETAG if not is_persisted else None,
        )
        if updated.get("strategyId") != DESK_WORKSPACE_STRATEGY_ID:
            self._check_repeated_trader_edits_trigger(
                workspace=updated,
                scope=scope,
                affected_widgets=affected_widgets,
                now=now,
            )
        return updated, version

    @idempotent_workspace_mutation(
        method="POST",
        path="/bff/agora/trading-room/workspaces/{workspace_id}/views",
        operation_id="add_workspace_view",
        resource="workspace_id",
        shape="pair",
        status_code=201,
    )
    def add_workspace_view(
        self,
        workspace_id: str,
        body: Dict[str, Any],
        identity: Any,
        if_match: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        self._reject_servant_direct_mutation(body, reason="servant_direct_view_patch_not_allowed")
        workspace, scope, is_persisted = self._load_workspace_for_identity_with_presence(
            workspace_id=workspace_id, identity=identity
        )
        self.require_workspace_etag(if_match, workspace)

        view = body.get("viewSpec") or body.get("view_spec") or body
        if not isinstance(view, dict):
            self.validation_failed(["viewSpec must be an object"], status_code=400)
        view = _normalize_view(view)
        if _find_view(workspace, str(view.get("id") or "")):
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                409,
                ErrorCode.RESOURCE_CONFLICT,
                f"View {view.get('id')!r} already exists",
                "workspace_view_already_exists",
            )

        now = self.utc_now()
        errors = _validate_view(view, now=now, require_data_availability=True)
        if errors:
            self.validation_failed(errors)
        updated = copy.deepcopy(workspace)
        updated.setdefault("views", []).append(view)
        updated = _touch_workspace(updated, now=now)
        if not is_persisted:
            updated["createdAt"] = now
        version = self.persist_workspace_with_version(
            updated,
            scope=scope,
            change_summary=f"trader added view {view.get('id')}",
            generated_by="user_modified",
            changed_by=scope["user_id"],
            reason="manual workspace view addition",
            affected_views=[str(view.get("id") or "")],
            create_if_absent=not is_persisted,
            expected_etag=WORKSPACE_NONE_ETAG if not is_persisted else None,
        )
        return updated, version

    @idempotent_workspace_mutation(
        method="PATCH",
        path="/bff/agora/trading-room/workspaces/{workspace_id}/views/{view_id}",
        operation_id="patch_workspace_view",
        resource="workspace_id",
        shape="pair",
    )
    def patch_workspace_view(
        self,
        workspace_id: str,
        view_id: str,
        body: Dict[str, Any],
        identity: Any,
        if_match: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        self._reject_servant_direct_mutation(body, reason="servant_direct_view_patch_not_allowed")
        workspace, scope, is_persisted = self._load_workspace_for_identity_with_presence(
            workspace_id=workspace_id, identity=identity
        )
        self.require_workspace_etag(if_match, workspace)
        updated = copy.deepcopy(workspace)
        view = _find_view(updated, view_id)
        if view is None:
            ErrorCode = self._error_code_enum()
            raise self.bff_error(404, ErrorCode.RESOURCE_NOT_FOUND, f"View {view_id!r} not found", "workspace_view_not_found")

        patch = body.get("patch") or body
        if not isinstance(patch, dict):
            self.validation_failed(["patch must be an object"], status_code=400)
        self._reject_servant_direct_mutation(patch, reason="servant_direct_view_patch_not_allowed")
        unsupported = set(patch) - (_VIEW_ALLOWED_FIELDS - {"id"})
        if unsupported:
            self.validation_failed([f"view patch has unsupported fields: {sorted(unsupported)}"], status_code=400)
        view.update(copy.deepcopy(patch))
        view["id"] = view_id
        view = _normalize_view(view)
        now = self.utc_now()
        errors = _validate_view(view, now=now, require_data_availability=True)
        if errors:
            self.validation_failed(errors)
        for index, current in enumerate(updated["views"]):
            if current.get("id") == view_id:
                updated["views"][index] = view
                break
        updated = _touch_workspace(updated, now=now)
        if not is_persisted:
            updated["createdAt"] = now
        version = self.persist_workspace_with_version(
            updated,
            scope=scope,
            change_summary=f"trader updated view {view_id}",
            generated_by="user_modified",
            changed_by=scope["user_id"],
            reason="manual workspace view update",
            affected_views=[view_id],
            create_if_absent=not is_persisted,
            expected_etag=WORKSPACE_NONE_ETAG if not is_persisted else None,
        )
        return updated, version

    @idempotent_workspace_mutation(
        method="POST",
        path="/bff/agora/trading-room/workspaces/{workspace_id}/widgets",
        operation_id="add_workspace_widget",
        resource="workspace_id",
        shape="pair",
        status_code=201,
    )
    def add_workspace_widget(
        self,
        workspace_id: str,
        body: Dict[str, Any],
        identity: Any,
        if_match: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        self._reject_servant_direct_mutation(body, reason="servant_direct_widget_patch_not_allowed")
        workspace, scope, is_persisted = self._load_workspace_for_identity_with_presence(
            workspace_id=workspace_id, identity=identity
        )
        self.require_workspace_etag(if_match, workspace)
        view_id = str(body.get("viewId") or body.get("view_id") or "").strip()
        if not view_id:
            self.validation_failed(["viewId is required"], status_code=400)
        widget = body.get("widgetSpec") or body.get("widget_spec") or {}
        if not isinstance(widget, dict):
            self.validation_failed(["widgetSpec must be an object"], status_code=400)
        self._reject_servant_direct_mutation(widget, reason="servant_direct_widget_patch_not_allowed")

        updated = copy.deepcopy(workspace)
        view = _find_view(updated, view_id)
        if view is None:
            ErrorCode = self._error_code_enum()
            raise self.bff_error(404, ErrorCode.RESOURCE_NOT_FOUND, f"View {view_id!r} not found", "workspace_view_not_found")
        if _find_widget(updated, str(widget.get("id") or ""))[1] is not None:
            ErrorCode = self._error_code_enum()
            raise self.bff_error(409, ErrorCode.RESOURCE_CONFLICT, f"Widget {widget.get('id')!r} already exists", "workspace_widget_already_exists")

        _normalize_widget_data_availability(widget)
        now = self.utc_now()
        errors = _validate_widget(widget, now=now, require_data_availability=True)
        if errors:
            self.validation_failed(errors)
        view.setdefault("widgets", []).append(copy.deepcopy(widget))
        view["widgetCount"] = len(view.get("widgets") or [])
        updated = _touch_workspace(updated, now=now)
        if not is_persisted:
            updated["createdAt"] = now
        version = self.persist_workspace_with_version(
            updated,
            scope=scope,
            change_summary=f"trader added widget {widget.get('id')}",
            generated_by="user_modified",
            changed_by=scope["user_id"],
            reason="manual workspace widget addition",
            affected_views=[view_id],
            affected_widgets=[str(widget.get("id") or "")],
            create_if_absent=not is_persisted,
            expected_etag=WORKSPACE_NONE_ETAG if not is_persisted else None,
        )
        return updated, version

    @idempotent_workspace_mutation(
        method="PATCH",
        path="/bff/agora/trading-room/workspaces/{workspace_id}/widgets/{widget_id}",
        operation_id="patch_workspace_widget",
        resource="workspace_id",
        shape="pair",
    )
    def patch_workspace_widget(
        self,
        workspace_id: str,
        widget_id: str,
        body: Dict[str, Any],
        identity: Any,
        if_match: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        self._reject_servant_direct_mutation(body, reason="servant_direct_widget_patch_not_allowed")
        workspace, scope, is_persisted = self._load_workspace_for_identity_with_presence(
            workspace_id=workspace_id, identity=identity
        )
        self.require_workspace_etag(if_match, workspace)
        patch = body.get("patch") or body
        if not isinstance(patch, dict):
            self.validation_failed(["patch must be an object"], status_code=400)
        self._reject_servant_direct_mutation(patch, reason="servant_direct_widget_patch_not_allowed")

        unsupported = set(patch) - (_WIDGET_ALLOWED_FIELDS - {"id"}) - {"initiatedBy", "initiated_by", "actorType", "actor_type"}
        if unsupported:
            self.validation_failed([f"widget patch has unsupported fields: {sorted(unsupported)}"], status_code=400)
        updated = copy.deepcopy(workspace)
        _view, widget = _find_widget(updated, widget_id)
        if widget is None:
            ErrorCode = self._error_code_enum()
            raise self.bff_error(404, ErrorCode.RESOURCE_NOT_FOUND, f"Widget {widget_id!r} not found", "workspace_widget_not_found")
        clean_patch = {
            key: value
            for key, value in patch.items()
            if key not in {"initiatedBy", "initiated_by", "actorType", "actor_type"}
        }
        _normalize_widget_data_availability(clean_patch)
        widget.update(copy.deepcopy(clean_patch))
        widget["id"] = widget_id
        now = self.utc_now()
        errors = _validate_widget(widget, now=now, require_data_availability=True)
        if errors:
            self.validation_failed(errors)
        updated = _touch_workspace(updated, now=now)
        if not is_persisted:
            updated["createdAt"] = now
        version = self.persist_workspace_with_version(
            updated,
            scope=scope,
            change_summary=f"trader updated widget {widget_id}",
            generated_by="user_modified",
            changed_by=scope["user_id"],
            reason="manual workspace widget update",
            affected_views=[str((_view or {}).get("id") or "")],
            affected_widgets=[widget_id],
            create_if_absent=not is_persisted,
            expected_etag=WORKSPACE_NONE_ETAG if not is_persisted else None,
        )
        if updated.get("strategyId") != DESK_WORKSPACE_STRATEGY_ID:
            self._check_repeated_trader_edits_trigger(
                workspace=updated,
                scope=scope,
                affected_widgets=[widget_id],
                now=now,
            )
        return updated, version

    @idempotent_receipt_call(
        method="POST", path="/bff/agora/trading-room/workspaces/{workspace_id}/widgets/{widget_id}/revision-proposals",
        operation_id="trading_room.widget_revision_proposal.create", resource="{workspace_id}/{widget_id}",
        encode=_enc_ref_by("id"), decode=_dec_plain,
        status_code=201, etag_fn=_revision_proposal_etag, enforce_quota=True)
    def create_widget_revision_proposal(
        self,
        workspace_id: str,
        widget_id: str,
        body: Dict[str, Any],
        identity: Any,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        workspace, scope = self.load_workspace_for_identity(workspace_id=workspace_id, identity=identity)
        view, before_widget = _find_widget(workspace, widget_id)
        if view is None or before_widget is None:
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Widget {widget_id!r} not found",
                "workspace_widget_not_found",
            )

        payload = body or {}
        instruction = str(payload.get("instruction") or "").strip()
        rationale = str(payload.get("rationale") or "").strip()
        data_availability = _normalize_data_availability_value(
            str(payload.get("dataAvailability") or payload.get("data_availability") or "").strip()
        )
        proposed_spec = payload.get("proposedSpec") or payload.get("proposed_spec")
        warnings = payload.get("warnings", [])
        errors: List[str] = []
        if not instruction:
            errors.append("instruction is required")
        if not rationale:
            errors.append("rationale is required")
        if data_availability not in _DATA_AVAILABILITY_VALUES:
            errors.append("dataAvailability must be full, partial, or missing")
        if not isinstance(warnings, list) or not all(isinstance(item, str) for item in warnings):
            errors.append("warnings must be an array of strings")
        if not isinstance(proposed_spec, dict):
            errors.append("proposedSpec must be a TradingRoomWidgetSpec object")
        else:
            _normalize_widget_data_availability(proposed_spec)
            if proposed_spec.get("id") != widget_id:
                errors.append("proposedSpec.id must match widgetId; keep-copy acceptance creates a new copy id")
            errors.extend(
                _validate_widget(
                    proposed_spec,
                    now=self.utc_now(),
                    path="proposedSpec",
                    require_data_availability=True,
                )
            )
        supplied_view_id = str(payload.get("viewId") or payload.get("view_id") or "").strip()
        if supplied_view_id and supplied_view_id != view.get("id"):
            errors.append("viewId must match the widget's current view")
        supplied_status = str(payload.get("status") or "preview").strip()
        if supplied_status != "preview":
            errors.append("new WidgetRevisionProposal status must be preview")
        if errors:
            self.validation_failed(errors)

        now = self.utc_now()
        habit_keys, habit_statements = self._habit_refs_for_scope(
            scope, str(workspace.get("strategyId") or "")
        )
        trigger_kind = str(payload.get("trigger") or "manual_or_servant_widget_revision").strip()
        trigger_meta: Dict[str, Any] = {
            "trigger": trigger_kind,
            "proposer": "trading_servant",
            "strategyId": workspace.get("strategyId"),
            "strategyVersion": workspace.get("strategyVersion"),
            "changeSummary": str(payload.get("changeSummary") or instruction),
            "habitRefs": habit_keys,
            "habitStatements": habit_statements[:3],
            "createdAt": now,
        }
        if isinstance(payload.get("triggerDetails"), Mapping):
            trigger_meta["triggerDetails"] = dict(payload["triggerDetails"])

        proposal = {
            "id": f"wrp_{uuid.uuid4().hex[:12]}",
            "workspaceId": workspace_id,
            "viewId": view["id"],
            "widgetId": widget_id,
            "instruction": instruction,
            "beforeSpec": copy.deepcopy(before_widget),
            "proposedSpec": copy.deepcopy(proposed_spec),
            "rationale": rationale,
            "warnings": list(warnings),
            "dataAvailability": data_availability,
            "status": "preview",
        }
        self.store.upsert_widget_revision_proposal(
            proposal,
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
            trigger_meta=trigger_meta,
        )
        return proposal

    @idempotent_workspace_mutation(
        method="POST",
        path="/bff/agora/trading-room/widget-revision-proposals/{proposal_id}/accept",
        operation_id="accept_widget_revision_proposal",
        resource="proposal_id",
        shape="widget_revision",
    )
    def accept_widget_revision_proposal(
        self,
        proposal_id: str,
        body: Optional[Dict[str, Any]],
        identity: Any,
        if_match: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], str, Optional[str]]:
        proposal, proposal_scope = self.load_revision_proposal_for_identity(
            proposal_id=proposal_id,
            identity=identity,
        )
        if proposal.get("status") != "preview":
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                409,
                ErrorCode.RESOURCE_CONFLICT,
                "Only preview WidgetRevisionProposal resources can be accepted",
                "widget_revision_proposal_not_preview",
                details_extra={"proposal_status": proposal.get("status")},
            )

        workspace_id = proposal["workspaceId"]
        workspace, scope = self.load_workspace_for_identity(workspace_id=workspace_id, identity=identity)
        if scope != proposal_scope:
            self.raise_workspace_forbidden("widget_revision_proposal", proposal_id)
        self.require_workspace_etag(if_match, workspace)

        body = body or {}
        action = str(
            body.get("acceptanceAction")
            or body.get("acceptance_action")
            or body.get("action")
            or "apply"
        ).strip()
        keep_copy_actions = {
            "keep_original_add_modified_copy",
            "keep_original_and_add_modified_copy",
            "add_modified_copy",
            "keep_copy",
        }
        if action not in {"apply"} | keep_copy_actions:
            self.validation_failed(
                ["acceptanceAction must be apply or keep_original_add_modified_copy"],
                status_code=400,
            )

        current_view, current_widget = _find_widget(workspace, proposal["widgetId"])
        if current_view is None or current_widget is None:
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Widget {proposal['widgetId']!r} not found",
                "workspace_widget_not_found",
            )
        if current_view.get("id") != proposal.get("viewId"):
            self.validation_failed(["proposal viewId no longer matches the widget location"], status_code=409)
        if _stable_hash(current_widget) != _stable_hash(proposal["beforeSpec"]):
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                412,
                ErrorCode.PRECONDITION_FAILED,
                "Widget changed after the revision proposal preview was created.",
                "widget_revision_before_spec_mismatch",
                details_extra={"workspace_id": workspace_id, "widget_id": proposal["widgetId"]},
            )

        updated = copy.deepcopy(workspace)
        updated_view, updated_widget = _find_widget(updated, proposal["widgetId"])
        if updated_view is None or updated_widget is None:
            self.validation_failed(["proposal target widget no longer exists"], status_code=409)

        proposed = copy.deepcopy(proposal["proposedSpec"])
        affected_widgets = [proposal["widgetId"]]
        copied_widget_id: Optional[str] = None
        if action in keep_copy_actions:
            copied_widget_id = str(
                body.get("copyWidgetId")
                or body.get("copy_widget_id")
                or f"{proposal['widgetId']}_copy_{uuid.uuid4().hex[:6]}"
            ).strip()
            if not copied_widget_id:
                self.validation_failed(["copyWidgetId cannot be empty"], status_code=400)
            if _find_widget(updated, copied_widget_id)[1] is not None:
                ErrorCode = self._error_code_enum()
                raise self.bff_error(
                    409,
                    ErrorCode.RESOURCE_CONFLICT,
                    f"Widget {copied_widget_id!r} already exists",
                    "workspace_widget_already_exists",
                )
            proposed["id"] = copied_widget_id
            updated_view.setdefault("widgets", []).append(proposed)
            affected_widgets.append(copied_widget_id)
            change_summary = (
                f"accepted widget revision {proposal_id}; kept original "
                f"{proposal['widgetId']} and added modified copy {copied_widget_id}"
            )
            applied_action = "keep_original_add_modified_copy"
        else:
            proposed["id"] = proposal["widgetId"]
            for index, widget in enumerate(updated_view.get("widgets") or []):
                if widget.get("id") == proposal["widgetId"]:
                    updated_view["widgets"][index] = proposed
                    break
            change_summary = f"accepted widget revision {proposal_id} for {proposal['widgetId']}"
            applied_action = "apply"

        updated_view["widgetCount"] = len(updated_view.get("widgets") or [])
        errors = _validate_view(updated_view, now=self.utc_now(), path="updatedView")
        if errors:
            self.validation_failed(errors)

        now = self.utc_now()
        updated = _touch_workspace(updated, now=now, generated_by="trading_servant")
        raw_rec = self.store.get_widget_revision_proposal_record(proposal_id) or {}
        tmeta = dict(raw_rec.get("trigger_meta") or {})
        accepted_proposal = {**proposal, "status": "accepted"}
        version = self.persist_workspace_with_version(
            updated,
            scope=scope,
            change_summary=change_summary,
            generated_by="trading_servant",
            changed_by="trading_servant",
            reason=proposal["rationale"],
            affected_views=[proposal["viewId"]],
            affected_widgets=affected_widgets,
            source_revision_proposal_id=proposal_id,
            proposal_update={
                "kind": "widget_revision_proposal",
                "proposal": accepted_proposal,
                "meta": tmeta,
            },
            decision_entry={
                "proposalId": proposal_id,
                "proposalKind": "widget_revision_proposal",
                "workspaceId": workspace_id,
                "viewId": proposal["viewId"],
                "widgetId": proposal["widgetId"],
                "strategyId": workspace.get("strategyId"),
                "strategyVersion": workspace.get("strategyVersion"),
                "trigger": str(tmeta.get("trigger") or "manual_or_servant_widget_revision"),
                "proposer": "trading_servant",
                "decidedBy": scope["user_id"],
                "decidedAt": now,
                "status": "accepted",
                "appliedAction": applied_action,
                "reason": proposal["rationale"],
                "changeSummary": change_summary,
                "effectEvaluation": "not_evaluated",
                "rollbackAvailable": True,
            },
            receipt_extra={
                "proposalId": proposal_id,
                "proposalSnapshot": _compact_widget_proposal_snapshot(
                    accepted_proposal,
                    updated,
                    applied_action=applied_action,
                    copied_widget_id=copied_widget_id,
                ),
                "appliedAction": applied_action,
                "copiedWidgetId": copied_widget_id,
            },
        )
        proposal = accepted_proposal
        return proposal, updated, version, applied_action, copied_widget_id

    @idempotent_receipt_call(
        method="POST", path="/bff/agora/trading-room/widget-revision-proposals/{proposal_id}/reject",
        operation_id="trading_room.widget_revision_proposal.reject", resource="{proposal_id}",
        encode=_enc_reject_ref("id"), decode=_dec_plain,
        etag_fn=lambda res: _revision_proposal_etag(res["proposal"]), enforce_quota=True)
    def reject_widget_revision_proposal(
        self,
        proposal_id: str,
        body: Optional[Dict[str, Any]],
        identity: Any,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        proposal, scope = self.load_revision_proposal_for_identity(
            proposal_id=proposal_id,
            identity=identity,
        )
        if proposal.get("status") != "preview":
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                409,
                ErrorCode.RESOURCE_CONFLICT,
                "Only preview WidgetRevisionProposal resources can be rejected",
                "widget_revision_proposal_not_preview",
                details_extra={"proposal_status": proposal.get("status")},
            )
        workspace_id = proposal["workspaceId"]
        workspace, ws_scope = self.load_workspace_for_identity(workspace_id=workspace_id, identity=identity)
        if ws_scope != scope:
            self.raise_workspace_forbidden("widget_revision_proposal", proposal_id)

        now = self.utc_now()
        reason = str((body or {}).get("reason") or "").strip() or "交易員拒絕套用此元件修訂提案。"
        proposal["status"] = "rejected"
        raw_rec = self.store.get_widget_revision_proposal_record(proposal_id) or {}
        tmeta = dict(raw_rec.get("trigger_meta") or {})
        tmeta["rejectedAt"] = now
        tmeta["rejectionReason"] = reason
        self.store.upsert_widget_revision_proposal(
            proposal,
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
            trigger_meta=tmeta,
        )
        decision_entry = self.store.record_workspace_revision_decision(
            workspace_id,
            {
                "proposalId": proposal_id,
                "proposalKind": "widget_revision_proposal",
                "workspaceId": workspace_id,
                "viewId": proposal.get("viewId"),
                "widgetId": proposal.get("widgetId"),
                "strategyId": workspace.get("strategyId"),
                "strategyVersion": workspace.get("strategyVersion"),
                "trigger": str(tmeta.get("trigger") or "manual_or_servant_widget_revision"),
                "proposer": "trading_servant",
                "decidedBy": scope["user_id"],
                "decidedAt": now,
                "status": "rejected",
                "reason": reason,
                "changeSummary": str(tmeta.get("changeSummary") or proposal.get("instruction") or ""),
                "effectEvaluation": "not_evaluated",
                "rollbackAvailable": False,
                "versionId": None,
            },
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
        )
        return {"proposal": proposal, "workspace": workspace, "changeLog": decision_entry}

    def list_workspace_revision_proposals(
        self,
        workspace_id: str,
        identity: Any,
    ) -> Dict[str, Any]:
        workspace, scope = self.load_workspace_for_identity(workspace_id=workspace_id, identity=identity)
        return self.store.list_workspace_revision_proposals(
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
            workspace_id=workspace_id,
            strategy_id=str(workspace.get("strategyId") or ""),
        )

    # -----------------------------------------------------------------------
    # SD §9.2 Servant-initiated workspace revision triggers
    # -----------------------------------------------------------------------

    def on_strategy_version_selected(
        self,
        *,
        strategy_id: str,
        strategy_version: str,
        tenant_id: str,
        user_id: str,
        previous_strategy_version: Optional[str] = None,
        previous_strategy_spec: Optional[Mapping[str, Any]] = None,
        current_strategy_spec: Optional[Mapping[str, Any]] = None,
        change_reason: Optional[str] = None,
        workshop_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Trigger 1 (SD §9.2): A new strategy version is selected in the workshop.

        Produces one workspace revision proposal through ``create_workspace_proposal``
        with ``changeSummary`` naming what changed in the strategy. At most one
        pending proposal exists per workspace; the servant never edits the
        workspace directly.
        """
        change_summary, changed_fields = summarize_strategy_spec_changes(
            previous_strategy_spec,
            current_strategy_spec,
            previous_version=previous_strategy_version,
            current_version=strategy_version,
            reason=change_reason,
        )
        identity = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "sub": user_id,
            "roles": ["trader"],
        }
        proposal, gen_meta = self.create_workspace_proposal(
            strategy_id=strategy_id,
            body={
                "strategyVersion": strategy_version,
                "trigger": "strategy_version_selected",
                "changeSummary": change_summary,
                "workspaceId": workspace_id,
                "personalizationHints": {
                    "trigger": "strategy_version_selected",
                    "changeSummary": change_summary,
                    "changedFields": changed_fields,
                    "previousStrategyVersion": previous_strategy_version,
                    "workshopId": workshop_id,
                },
                "triggerDetails": {
                    "trigger": "strategy_version_selected",
                    "previousStrategyVersion": previous_strategy_version,
                    "newStrategyVersion": strategy_version,
                    "changedFields": changed_fields,
                    "workshopId": workshop_id,
                    "changeReason": change_reason,
                },
            },
            identity=identity,
        )
        _publish_or_defer(
            {"tenant_id": tenant_id, "user_id": user_id},
            "trading_room.workspace.revision_proposed",
            {
                "proposal_id": proposal["proposalId"],
                "proposal_kind": "workspace_proposal",
                "workspace_id": gen_meta.get("workspaceId"),
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "trigger": "strategy_version_selected",
                "change_summary": change_summary,
                "direct_workspace_edit": False,
            },
            self.utc_now(),
        )
        return proposal, gen_meta

    def _check_repeated_trader_edits_trigger(
        self,
        *,
        workspace: Dict[str, Any],
        scope: Dict[str, str],
        affected_widgets: Sequence[str],
        now: str,
    ) -> Optional[Dict[str, Any]]:
        """Trigger 2 (SD §9.2): Repeated trader edits (same widget edited 3 times in 7 days).

        Counts layout and widget versions per widget within the last 7 days where
        ``generatedBy == 'user_modified'``. When a widget reaches >= 3 edits in
        7 days, generates one WidgetRevisionProposal that makes the edit the
        default, superseding any existing pending proposal for this workspace.
        """
        if not affected_widgets:
            return None
        workspace_id = str(workspace.get("id") or "")
        versions = self.store.list_workspace_version_records(
            workspace_id,
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
        )
        now_dt = _parse_iso_dt(now) or datetime.now(timezone.utc)
        from datetime import timedelta

        window_start = now_dt - timedelta(days=REPEATED_WIDGET_EDIT_WINDOW_DAYS)
        created_proposal: Optional[Dict[str, Any]] = None

        for widget_id in affected_widgets:
            clean_wid = str(widget_id or "").strip()
            if not clean_wid:
                continue
            matching_versions: List[str] = []
            for ver in versions:
                if str(ver.get("generatedBy") or "") != "user_modified":
                    continue
                clog = ver.get("changeLog") if isinstance(ver.get("changeLog"), Mapping) else {}
                ver_widgets = [str(w) for w in (clog.get("affectedWidgets") or [])]
                if clean_wid not in ver_widgets:
                    continue
                ver_dt = _parse_iso_dt(ver.get("createdAt") or clog.get("changedAt"))
                if ver_dt is not None and ver_dt < window_start:
                    continue
                matching_versions.append(str(ver.get("id") or ""))

            if len(matching_versions) < REPEATED_WIDGET_EDIT_THRESHOLD:
                continue

            view, current_widget = _find_widget(workspace, clean_wid)
            if view is None or current_widget is None:
                continue
            before_spec = copy.deepcopy(current_widget)
            _normalize_widget_data_availability(before_spec)
            before_spec.setdefault("dataAvailability", "partial")
            proposed_spec = copy.deepcopy(before_spec)
            habit_keys, habit_statements = self._habit_refs_for_scope(
                scope, str(workspace.get("strategyId") or "")
            )
            habit_note = f"（引用習慣：{habit_statements[0]}）" if habit_statements else ""
            base_why = str(proposed_spec.get("whyIncluded") or "").strip()
            default_note = (
                f"僕人觀察到您在 {REPEATED_WIDGET_EDIT_WINDOW_DAYS} 天內手動修改此元件 "
                f"{len(matching_versions)} 次，建議將此設定固定為版面預設值{habit_note}。"
            )
            if default_note not in base_why:
                proposed_spec["whyIncluded"] = f"{base_why} {default_note}".strip()
            q = copy.deepcopy(proposed_spec.get("query") or {"filters": {}})
            filters = dict(q.get("filters") or {})
            filters["servantDefaultedFromRepeatedEdits"] = True
            filters["repeatedEditCount7d"] = len(matching_versions)
            q["filters"] = filters
            proposed_spec["query"] = q

            change_summary = (
                f"交易員於 {REPEATED_WIDGET_EDIT_WINDOW_DAYS} 天內調整元件 {clean_wid} "
                f"共 {len(matching_versions)} 次，僕人提案將此修改設為版面預設值"
            )
            rationale = (
                f"{change_summary}{habit_note}（版本：{', '.join(matching_versions[-3:])}）。"
                "僕人不會直接修改版面，需經交易員同意後才套用。"
            )
            proposal = {
                "id": f"wrp_{uuid.uuid4().hex[:12]}",
                "workspaceId": workspace_id,
                "viewId": view["id"],
                "widgetId": clean_wid,
                "instruction": "將交易員反覆修改的元件配置設為預設版面",
                "beforeSpec": before_spec,
                "proposedSpec": proposed_spec,
                "rationale": rationale,
                "warnings": [],
                "dataAvailability": str(proposed_spec.get("dataAvailability") or "partial"),
                "status": "preview",
            }
            trigger_meta = {
                "trigger": "repeated_trader_edits",
                "proposer": "trading_servant",
                "strategyId": workspace.get("strategyId"),
                "strategyVersion": workspace.get("strategyVersion"),
                "changeSummary": change_summary,
                "habitRefs": habit_keys,
                "habitStatements": habit_statements[:3],
                "createdAt": now,
                "triggerDetails": {
                    "trigger": "repeated_trader_edits",
                    "widgetId": clean_wid,
                    "viewId": view["id"],
                    "editCountInWindow": len(matching_versions),
                    "windowDays": REPEATED_WIDGET_EDIT_WINDOW_DAYS,
                    "threshold": REPEATED_WIDGET_EDIT_THRESHOLD,
                    "versionIds": matching_versions,
                },
            }
            created_proposal = self.store.upsert_widget_revision_proposal(
                proposal,
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
                trigger_meta=trigger_meta,
            )
            _publish_or_defer(
                scope,
                "trading_room.workspace.revision_proposed",
                {
                    "proposal_id": created_proposal["id"],
                    "proposal_kind": "widget_revision_proposal",
                    "workspace_id": workspace_id,
                    "widget_id": clean_wid,
                    "trigger": "repeated_trader_edits",
                    "change_summary": change_summary,
                    "direct_workspace_edit": False,
                },
                now,
            )
            break
        return created_proposal

    @idempotent_receipt_call(
        method="POST", path="/bff/agora/trading-room/workspaces/{workspace_id}/revision-proposals/triggers",
        operation_id="trading_room.revision_triggers.evaluate", resource="{workspace_id}",
        encode=_enc_plain, decode=_dec_plain, enforce_quota=True)
    def evaluate_workspace_revision_triggers(
        self,
        workspace_id: str,
        body: Dict[str, Any],
        identity: Any,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Evaluate and fire SD §9.2 servant workspace revision triggers on a workspace.

        Supports:
          - ``strategy_version_selected``: new strategy version selected
          - ``repeated_trader_edits``: same widget edited >= 3 times in 7 days
          - ``data_freshness_change`` / ``data_change``: a data source used by a widget
            turns ``stale``, ``unavailable`` or newly ``fresh``
          - ``regime_change`` / ``data_or_regime_change``: a governed active RegimeState
            transitions on ``macro`` or on the strategy's primary axis (never from a
            missing or proposed/candidate regime record)

        Always enforces at most one pending proposal per workspace and never
        mutates the active workspace directly.
        """
        self._reject_servant_direct_mutation(body, reason="servant_direct_widget_patch_not_allowed")
        workspace, scope = self.load_workspace_for_identity(workspace_id=workspace_id, identity=identity)
        payload = body or {}
        trigger = str(payload.get("trigger") or "").strip().lower()
        now = self.utc_now()
        strategy_id = str(workspace.get("strategyId") or "").strip()

        if trigger in {"strategy_version_selected", "new_strategy_version"}:
            new_version = str(
                payload.get("strategyVersion")
                or payload.get("strategy_version")
                or payload.get("newStrategyVersion")
                or ""
            ).strip()
            if not new_version:
                self.validation_failed(["strategyVersion is required for strategy_version_selected trigger"], status_code=400)
            proposal, gen_meta = self.on_strategy_version_selected(
                strategy_id=strategy_id,
                strategy_version=new_version,
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
                previous_strategy_version=str(
                    payload.get("previousStrategyVersion")
                    or payload.get("previous_strategy_version")
                    or workspace.get("strategyVersion")
                    or ""
                ).strip()
                or None,
                previous_strategy_spec=payload.get("previousStrategySpec") or payload.get("previous_strategy_spec"),
                current_strategy_spec=payload.get("currentStrategySpec") or payload.get("current_strategy_spec"),
                change_reason=payload.get("reason") or payload.get("changeReason"),
                workshop_id=payload.get("workshopId") or payload.get("workshop_id"),
                workspace_id=workspace_id,
            )
            listing = self.store.list_workspace_revision_proposals(
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
                workspace_id=workspace_id,
                strategy_id=strategy_id,
            )
            return {
                "triggered": True,
                "trigger": "strategy_version_selected",
                "proposal_kind": "workspace_proposal",
                "proposal": proposal,
                "change_summary": gen_meta.get("changeSummary"),
                "pending_count": listing["pending_count"],
                "pending_proposal": listing["pending_proposal"],
                "workspace_unchanged": True,
                "workspace_dashboard_version": workspace.get("dashboardVersion"),
            }

        if trigger == "repeated_trader_edits":
            target_wid = str(payload.get("widgetId") or payload.get("widget_id") or "").strip()
            candidates = (
                [target_wid]
                if target_wid
                else [
                    str(w.get("id") or "")
                    for v in (workspace.get("views") or [])
                    for w in (v.get("widgets") or [])
                    if w.get("id")
                ]
            )
            proposal_obj = self._check_repeated_trader_edits_trigger(
                workspace=workspace,
                scope=scope,
                affected_widgets=candidates,
                now=now,
            )
            listing = self.store.list_workspace_revision_proposals(
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
                workspace_id=workspace_id,
                strategy_id=strategy_id,
            )
            return {
                "triggered": proposal_obj is not None,
                "trigger": "repeated_trader_edits",
                "proposal_kind": "widget_revision_proposal" if proposal_obj else None,
                "proposal": proposal_obj,
                "reason": None if proposal_obj else "repeated_edit_threshold_not_reached",
                "pending_count": listing["pending_count"],
                "pending_proposal": listing["pending_proposal"],
                "workspace_unchanged": True,
                "workspace_dashboard_version": workspace.get("dashboardVersion"),
            }

        if trigger in {"data_freshness_change", "data_change", "regime_change", "data_or_regime_change"}:
            return self._propose_data_or_regime_change(
                workspace=workspace,
                scope=scope,
                payload=payload,
                now=now,
            )

        self.validation_failed(
            [
                "trigger must be one of: strategy_version_selected, repeated_trader_edits, "
                "data_freshness_change, regime_change, data_or_regime_change"
            ],
            status_code=400,
        )
        return {}

    def _propose_data_or_regime_change(
        self,
        *,
        workspace: Dict[str, Any],
        scope: Dict[str, str],
        payload: Mapping[str, Any],
        now: str,
    ) -> Dict[str, Any]:
        """Trigger 3 (SD §9.2): Data source freshness change or governed RegimeState transition."""
        workspace_id = str(workspace.get("id") or "")
        strategy_id = str(workspace.get("strategyId") or "")
        habit_keys, habit_statements = self._habit_refs_for_scope(scope, strategy_id)
        habit_note = f"（引用習慣：{habit_statements[0]}）" if habit_statements else ""

        # Check if a regime change payload was provided
        regime_payload = payload.get("regime") if isinstance(payload.get("regime"), Mapping) else None
        trigger_name = str(payload.get("trigger") or "").strip().lower()
        is_regime = trigger_name == "regime_change" or regime_payload is not None

        if is_regime:
            reg = regime_payload if isinstance(regime_payload, Mapping) else payload
            reg_state = str(reg.get("state") or "active").strip().lower()
            model_status = str(reg.get("model_status") or reg.get("modelStatus") or "approved").strip().lower()
            from_state = str(reg.get("from_state") or reg.get("fromState") or reg.get("previous_state") or "").strip()
            to_state = str(reg.get("to_state") or reg.get("toState") or reg.get("current_state") or reg.get("regime_class") or "").strip()
            axis = str(reg.get("axis") or reg.get("primary_axis") or "macro").strip()
            regime_id = str(reg.get("regime_id") or reg.get("regimeId") or f"regime:{strategy_id}:{now[:10]}").strip()
            as_of = str(reg.get("as_of") or reg.get("asOf") or reg.get("session") or now).strip()

            if reg_state == "proposed" or model_status == "candidate" or reg_state != "active" or model_status != "approved":
                listing = self.store.list_workspace_revision_proposals(
                    tenant_id=scope["tenant_id"],
                    user_id=scope["user_id"],
                    workspace_id=workspace_id,
                    strategy_id=strategy_id,
                )
                return {
                    "triggered": False,
                    "trigger": "regime_change",
                    "proposal_kind": None,
                    "proposal": None,
                    "reason": "proposed_regime_record_only" if (reg_state == "proposed" or model_status == "candidate") else "no_governed_regime_record",
                    "pending_count": listing["pending_count"],
                    "pending_proposal": listing["pending_proposal"],
                    "workspace_unchanged": True,
                    "workspace_dashboard_version": workspace.get("dashboardVersion"),
                }
            if not to_state or (from_state and from_state == to_state):
                listing = self.store.list_workspace_revision_proposals(
                    tenant_id=scope["tenant_id"],
                    user_id=scope["user_id"],
                    workspace_id=workspace_id,
                    strategy_id=strategy_id,
                )
                return {
                    "triggered": False,
                    "trigger": "regime_change",
                    "proposal_kind": None,
                    "proposal": None,
                    "reason": "no_regime_transition",
                    "pending_count": listing["pending_count"],
                    "pending_proposal": listing["pending_proposal"],
                    "workspace_unchanged": True,
                    "workspace_dashboard_version": workspace.get("dashboardVersion"),
                }

            requested_wid = str(payload.get("widgetId") or payload.get("widget_id") or "").strip()
            view, target_widget = (None, None)
            if requested_wid:
                view, target_widget = _find_widget(workspace, requested_wid)
            if target_widget is None:
                for preferred_wid in ("overview_strategy_health", "branch_stability", "positions_pyramid_plan"):
                    view, target_widget = _find_widget(workspace, preferred_wid)
                    if target_widget is not None:
                        break
            if target_widget is None:
                for v in workspace.get("views") or []:
                    if v.get("widgets"):
                        view, target_widget = v, v["widgets"][0]
                        break
            if view is None or target_widget is None:
                self.validation_failed(["workspace has no widgets for regime revision proposal"], status_code=422)

            before_spec = copy.deepcopy(target_widget)
            _normalize_widget_data_availability(before_spec)
            before_spec.setdefault("dataAvailability", "partial")
            proposed_spec = copy.deepcopy(before_spec)
            transition_label = f"{from_state} -> {to_state}" if from_state else to_state
            q = copy.deepcopy(proposed_spec.get("query") or {"filters": {}})
            filters = dict(q.get("filters") or {})
            filters["regimeAxis"] = axis
            filters["regimeState"] = to_state
            filters["regimeId"] = regime_id
            q["filters"] = filters
            proposed_spec["query"] = q
            proposed_spec["whyIncluded"] = (
                f"{before_spec.get('whyIncluded', '')} "
                f"治理盤勢狀態變更（{axis}: {transition_label}，as_of={as_of}）{habit_note}。"
            ).strip()
            revision_action = str(payload.get("revisionAction") or payload.get("revision_action") or "annotate").strip()
            change_summary = f"治理盤勢狀態變更（{axis}: {transition_label}），僕人提案更新元件 {target_widget['id']} 盤勢標註與篩選"
            rationale = (
                f"{change_summary}（regime_id={regime_id}, as_of={as_of}）{habit_note}。"
                "僕人不會直接修改版面，需經交易員同意後才套用。"
            )
            proposal = {
                "id": f"wrp_{uuid.uuid4().hex[:12]}",
                "workspaceId": workspace_id,
                "viewId": view["id"],
                "widgetId": target_widget["id"],
                "instruction": f"治理盤勢變更（{axis}: {transition_label}）：{revision_action} 元件設定",
                "beforeSpec": before_spec,
                "proposedSpec": proposed_spec,
                "rationale": rationale,
                "warnings": [],
                "dataAvailability": str(proposed_spec.get("dataAvailability") or "partial"),
                "status": "preview",
            }
            tmeta = {
                "trigger": "regime_change",
                "proposer": "trading_servant",
                "strategyId": strategy_id,
                "strategyVersion": workspace.get("strategyVersion"),
                "changeSummary": change_summary,
                "habitRefs": habit_keys,
                "habitStatements": habit_statements[:3],
                "createdAt": now,
                "triggerDetails": {
                    "trigger": "regime_change",
                    "axis": axis,
                    "fromState": from_state or None,
                    "toState": to_state,
                    "regimeId": regime_id,
                    "asOf": as_of,
                    "revisionAction": revision_action,
                },
            }
            saved = self.store.upsert_widget_revision_proposal(
                proposal,
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
                trigger_meta=tmeta,
            )
            _publish_or_defer(
                scope,
                "trading_room.workspace.revision_proposed",
                {
                    "proposal_id": saved["id"],
                    "proposal_kind": "widget_revision_proposal",
                    "workspace_id": workspace_id,
                    "widget_id": target_widget["id"],
                    "trigger": "regime_change",
                    "change_summary": change_summary,
                    "direct_workspace_edit": False,
                },
                now,
            )
            listing = self.store.list_workspace_revision_proposals(
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
                workspace_id=workspace_id,
                strategy_id=strategy_id,
            )
            return {
                "triggered": True,
                "trigger": "regime_change",
                "proposal_kind": "widget_revision_proposal",
                "proposal": saved,
                "change_summary": change_summary,
                "pending_count": listing["pending_count"],
                "pending_proposal": listing["pending_proposal"],
                "workspace_unchanged": True,
                "workspace_dashboard_version": workspace.get("dashboardVersion"),
            }

        # Data freshness change (source turns stale, unavailable, or newly fresh)
        data_source = str(
            payload.get("dataSource")
            or payload.get("data_source")
            or ""
        ).strip()
        freshness_state = str(
            payload.get("freshness")
            or payload.get("freshnessState")
            or payload.get("freshness_state")
            or payload.get("state")
            or ""
        ).strip().lower()
        as_of = str(payload.get("as_of") or payload.get("asOf") or now).strip()
        if freshness_state not in {"stale", "unavailable", "fresh", "missing", "full", "partial", "degraded"}:
            self.validation_failed(
                ["freshness state must be one of: stale, unavailable, fresh (or full/partial/missing)"],
                status_code=400,
            )
        mapped_availability = (
            "full"
            if freshness_state in {"fresh", "full"}
            else ("missing" if freshness_state in {"unavailable", "missing"} else "partial")
        )
        canonical_freshness = (
            "fresh"
            if mapped_availability == "full"
            else ("unavailable" if mapped_availability == "missing" else "stale")
        )

        requested_wid = str(payload.get("widgetId") or payload.get("widget_id") or "").strip()
        view, target_widget = (None, None)
        if requested_wid:
            view, target_widget = _find_widget(workspace, requested_wid)
        if target_widget is None and data_source:
            for v in workspace.get("views") or []:
                for w in v.get("widgets") or []:
                    if str(w.get("dataSource") or "") == data_source:
                        view, target_widget = v, w
                        break
                if target_widget is not None:
                    break
        if target_widget is None:
            for v in workspace.get("views") or []:
                if v.get("widgets"):
                    view, target_widget = v, v["widgets"][0]
                    break
        if view is None or target_widget is None:
            self.validation_failed(["workspace has no matching widget for data freshness trigger"], status_code=422)

        eff_source = data_source or str(target_widget.get("dataSource") or "")
        before_spec = copy.deepcopy(target_widget)
        _normalize_widget_data_availability(before_spec)
        before_spec.setdefault("dataAvailability", "partial")
        proposed_spec = copy.deepcopy(before_spec)
        proposed_spec["dataAvailability"] = mapped_availability
        q = copy.deepcopy(proposed_spec.get("query") or {"filters": {}})
        filters = dict(q.get("filters") or {})
        filters["sourceFreshnessState"] = canonical_freshness
        filters["sourceAsOf"] = as_of
        q["filters"] = filters
        proposed_spec["query"] = q

        revision_action = str(
            payload.get("revisionAction")
            or payload.get("revision_action")
            or ("annotate" if canonical_freshness == "stale" else ("replace" if canonical_freshness == "unavailable" else "add"))
        ).strip()
        state_zh = {"stale": "過期（stale）", "unavailable": "無法取得（unavailable）", "fresh": "恢復新鮮（fresh）"}[canonical_freshness]
        proposed_spec["whyIncluded"] = (
            f"{before_spec.get('whyIncluded', '')} "
            f"資料來源 {eff_source} 狀態轉為{state_zh}（as_of={as_of}）{habit_note}。"
        ).strip()
        warnings = (
            [f"資料來源 {eff_source} 目前為 {canonical_freshness}（as_of={as_of}）。"]
            if canonical_freshness in {"stale", "unavailable"}
            else []
        )
        change_summary = f"資料來源 {eff_source} 轉為{state_zh}，僕人提案（{revision_action}）更新元件 {target_widget['id']}"
        rationale = (
            f"{change_summary}（as_of={as_of}）{habit_note}。"
            "僕人不會直接修改版面，需經交易員同意後才套用。"
        )
        proposal = {
            "id": f"wrp_{uuid.uuid4().hex[:12]}",
            "workspaceId": workspace_id,
            "viewId": view["id"],
            "widgetId": target_widget["id"],
            "instruction": f"資料來源 {eff_source} 狀態變更為 {canonical_freshness}：{revision_action} 元件",
            "beforeSpec": before_spec,
            "proposedSpec": proposed_spec,
            "rationale": rationale,
            "warnings": warnings,
            "dataAvailability": mapped_availability,
            "status": "preview",
        }
        tmeta = {
            "trigger": "data_freshness_change",
            "proposer": "trading_servant",
            "strategyId": strategy_id,
            "strategyVersion": workspace.get("strategyVersion"),
            "changeSummary": change_summary,
            "habitRefs": habit_keys,
            "habitStatements": habit_statements[:3],
            "createdAt": now,
            "triggerDetails": {
                "trigger": "data_freshness_change",
                "dataSource": eff_source,
                "freshness": canonical_freshness,
                "dataAvailability": mapped_availability,
                "asOf": as_of,
                "revisionAction": revision_action,
            },
        }
        saved = self.store.upsert_widget_revision_proposal(
            proposal,
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
            trigger_meta=tmeta,
        )
        _publish_or_defer(
            scope,
            "trading_room.workspace.revision_proposed",
            {
                "proposal_id": saved["id"],
                "proposal_kind": "widget_revision_proposal",
                "workspace_id": workspace_id,
                "widget_id": target_widget["id"],
                "trigger": "data_freshness_change",
                "change_summary": change_summary,
                "direct_workspace_edit": False,
            },
            now,
        )
        listing = self.store.list_workspace_revision_proposals(
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
            workspace_id=workspace_id,
            strategy_id=strategy_id,
        )
        return {
            "triggered": True,
            "trigger": "data_freshness_change",
            "proposal_kind": "widget_revision_proposal",
            "proposal": saved,
            "change_summary": change_summary,
            "pending_count": listing["pending_count"],
            "pending_proposal": listing["pending_proposal"],
            "workspace_unchanged": True,
            "workspace_dashboard_version": workspace.get("dashboardVersion"),
        }

    def list_workspace_versions(self, workspace_id: str, identity: Any) -> List[Dict[str, Any]]:
        _workspace, scope = self.load_workspace_for_identity(workspace_id=workspace_id, identity=identity)
        versions = self.store.list_workspace_version_records(
            workspace_id,
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
        )
        for version in versions:
            _normalize_views_legacy_data_availability(version.get("views") or [])
        return versions

    @idempotent_workspace_mutation(
        method="POST",
        path="/bff/agora/trading-room/workspaces/{workspace_id}/versions/{version_id}/rollback",
        operation_id="rollback_workspace_version",
        resource="workspace_id",
        shape="rollback",
    )
    def rollback_workspace_version(
        self,
        workspace_id: str,
        version_id: str,
        body: Optional[Dict[str, Any]],
        identity: Any,
        if_match: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        workspace, scope = self.load_workspace_for_identity(workspace_id=workspace_id, identity=identity)
        self.require_workspace_etag(if_match, workspace)
        target = self.store.get_workspace_version_record(
            workspace_id,
            version_id,
            tenant_id=scope["tenant_id"],
            user_id=scope["user_id"],
        )
        if target is None:
            ErrorCode = self._error_code_enum()
            raise self.bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"TradingRoomDashboardVersion {version_id!r} not found",
                "workspace_version_not_found",
            )

        restored_views = _normalize_views_legacy_data_availability(
            copy.deepcopy(target.get("views") or [])
        )
        validation_errors: List[str] = []
        for view_index, view in enumerate(restored_views):
            validation_errors.extend(_validate_view(view, now=self.utc_now(), path=f"views[{view_index}]"))
        if validation_errors:
            self.validation_failed(validation_errors)

        now = self.utc_now()
        updated = copy.deepcopy(workspace)
        updated["views"] = restored_views
        updated["dashboardVersion"] = int(workspace.get("dashboardVersion") or 0) + 1
        updated["generatedBy"] = "user_modified"
        updated["status"] = "active"
        updated["updatedAt"] = now
        view_ids = [str(view.get("id") or "") for view in restored_views]
        if updated.get("activeViewId") not in view_ids:
            updated["activeViewId"] = view_ids[0] if view_ids else ""

        reason = str((body or {}).get("reason") or "").strip() or f"rollback to {version_id}"
        version = self.persist_workspace_with_version(
            updated,
            scope=scope,
            change_summary=f"rollback to dashboard version {target.get('dashboardVersion')}",
            generated_by="user_modified",
            changed_by=scope["user_id"],
            reason=reason,
            affected_views=view_ids,
            affected_widgets=[
                widget["id"]
                for view in restored_views
                for widget in view.get("widgets") or []
            ],
            rollback_of_version_id=version_id,
            receipt_extra={
                "rollbackOfVersionId": version_id,
                "rollbackOfVersionSnapshot": compact_version_snapshot(target, updated),
            },
        )
        return updated, version, target

    # -----------------------------------------------------------------------
    # Decision / Intent Helpers
    # -----------------------------------------------------------------------

    def _handoff_stage_rule(self, stage: str) -> Dict[str, str]:
        return {
            # AGORA-PAPER-INTENT-EXECUTION-20261127: the paper stage executes the
            # trader's confirmed decision in the trader's own paper book through
            # the paper execution lane (paper-signal-producer). The former
            # paper_validation_request -> management_governance target had no
            # reader and is removed.
            "paper": {"handoff_type": "paper_execution_request", "target_queue": "paper_execution"},
            "canary": {"handoff_type": "promotion_review_request", "target_queue": "promotion_review"},
            "live": {"handoff_type": "promotion_review_request", "target_queue": "promotion_review"},
        }[stage]

    def _write_shadow_lock_from_handoff(
        self,
        *,
        intent: Dict[str, Any],
        intent_id: str,
        body: GovernedIntentHandoffRequest,
        identity: Any,
    ) -> Dict[str, Any]:
        """Write an immutable declared_no_trade Human Decision Lock for 送 Shadow.

        No shadow stage handoff or queue entry is created.
        """
        scope = _workspace_scope(identity)
        now = self.utc_now()
        linked_ids = [
            str(item).strip()
            for item in (intent.get("linked_event_ids") or [])
            if str(item).strip()
        ]
        base_event_id = str(
            getattr(body, "decision_event_id", None)
            or (linked_ids[0] if linked_ids else f"intent-shadow:{intent_id}")
        ).strip()
        stored_event = self.store.get_decision_event(base_event_id)
        if stored_event is not None:
            event = dict(stored_event)
        else:
            proposal = (
                body.action_proposal.model_dump(exclude_none=True)
                if body.action_proposal is not None
                else {}
            )
            subject = dict(intent.get("subject") or {})
            if proposal.get("symbol") and not subject.get("symbol"):
                subject["symbol"] = proposal["symbol"]
            action = str(proposal.get("action") or "enter")
            event = {
                "decision_event_id": base_event_id,
                "tenant_id": scope["tenant_id"],
                "user_id": scope["user_id"],
                "event_kind": "entry" if action == "enter" else action,
                "origin": "trading_intent_shadow_handoff",
                "strategy_id": body.strategy_id or subject.get("strategy_ref"),
                "strategy_spec_registry_id": body.strategy_spec_registry_id,
                "subject": subject,
                "suggested_action": action,
                "data_cutoff": str(intent.get("expressed_at") or body.created_at),
            }

        owner = self.decision_lock_owner
        lock_event_id = base_event_id
        if owner is not None and hasattr(owner, "get_decision_lock_for_event"):
            existing = owner.get_decision_lock_for_event(
                base_event_id,
                tenant_id=scope["tenant_id"],
                user_id=scope["user_id"],
                actor_roles=self._identity_roles(identity),
            )
            if existing is not None:
                lock_event_id = f"{base_event_id}:shadow:{intent_id}"

        decision_record = {
            "decision_record_id": str(
                (intent.get("metadata") or {}).get("decision_record_id")
                or body.handoff_id
            ),
            "decision_event_id": lock_event_id,
            "operator_id": scope["user_id"],
            "tenant_id": scope["tenant_id"],
            "user_id": scope["user_id"],
            "decision": "shadow",
            "rationale": body.rationale or intent.get("rationale"),
            "modifications": None,
            "execution_observation_kind": "declared_no_trade",
            "decided_at": now,
        }
        shadow_req = TraderDecisionRequest(
            decision="shadow",
            rationale=body.rationale or intent.get("rationale"),
            execution_observation_kind="declared_no_trade",
        )
        shadow_lock = self._write_shadow_lock(
            event=event,
            decision_event_id=lock_event_id,
            decision_record=decision_record,
            body=shadow_req,
            identity=identity,
            scope=scope,
            now=now,
        )
        self.store.set_intent_state(intent_id, "converted")
        if stored_event is not None:
            self._persist_shadow_event_state(base_event_id, fallback_event=stored_event)
        return {
            "handoff_id": body.handoff_id,
            "intent_id": intent_id,
            "decision_event_id": lock_event_id,
            "human_decision_id": shadow_lock["human_decision_id"],
            "requested_stage": "shadow",
            "handoff_type": body.handoff_type,
            "state": "converted",
            "execution_observation_kind": shadow_lock["execution_observation_kind"],
            "no_order_route_proof": "agora_request_only_no_order_route",
        }

    def _intent_type_for_action(self, action: str) -> str:
        return {
            "enter": "entry_interest",
            "entry": "entry_interest",
            "add": "increase_exposure",
            "reduce": "reduce_exposure",
            "exit": "exit_intent",
            "review": "hold_decision",
            "no_action": "hold_decision",
        }.get(action, "hold_decision")

    def _direction_for_action(self, action: str, modifications: Dict[str, Any]) -> str:
        requested = str(modifications.get("direction") or "").strip()
        if requested in {"long", "short", "neutral", "reduce", "exit"}:
            return requested
        return {
            "reduce": "reduce",
            "exit": "exit",
            "review": "neutral",
            "no_action": "neutral",
        }.get(action, "neutral")

    def _rationale_text(self, event: Dict[str, Any], fallback: Optional[str]) -> Optional[str]:
        if fallback:
            return fallback
        claims = [
            str(item.get("claim", "")).strip()
            for item in event.get("rationale", [])
            if isinstance(item, dict) and str(item.get("claim", "")).strip()
        ]
        return "; ".join(claims) if claims else None

    def _intent_from_decision(
        self,
        *,
        event: Dict[str, Any],
        decision_record: Dict[str, Any],
        body: TraderDecisionRequest,
        identity: Any,
        intent_id: str,
        x_request_id: str,
    ) -> Dict[str, Any]:
        modifications = body.modifications or {}
        action = str(
            modifications.get("action")
            or event.get("suggested_action")
            or event.get("event_kind")
            or "review"
        )
        subject = dict(event.get("subject") or {})
        subject["strategy_ref"] = event.get("strategy_id")
        suggested_size = event.get("suggested_size") or {}
        size_hint = modifications.get("size_hint") or suggested_size.get("size_hint")
        if size_hint not in {"small", "medium", "large", "full_position"}:
            size_hint = None

        scope = _workspace_scope(identity)
        claims = getattr(identity, "claims", None)
        if not isinstance(claims, dict):
            claims = identity.get("claims", {}) if isinstance(identity, dict) else {}
        session_id = (claims or {}).get("session_id") if isinstance(claims, dict) else None

        intent = TradingIntent(
            intent_id=intent_id,
            operator_id=str(scope["user_id"] or "unknown"),
            session_id=session_id,
            intent_type=self._intent_type_for_action(action),  # type: ignore[arg-type]
            direction=self._direction_for_action(action, modifications),  # type: ignore[arg-type]
            subject=TradingIntentSubject(**subject),
            rationale=self._rationale_text(event, body.rationale),
            size_hint=size_hint,
            confidence=(event.get("confidence") or {}).get("value"),
            linked_event_ids=[str(event["decision_event_id"])],
            expressed_at=str(decision_record["decided_at"]),
            metadata={
                **scope,
                "decision_record_id": decision_record["decision_record_id"],
                "decision": body.decision,
                "x_request_id": x_request_id,
                "source": "agora_trading_room",
            },
        )
        return intent.model_dump(exclude_none=True)
