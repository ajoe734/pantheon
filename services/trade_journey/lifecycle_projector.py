"""Durable canonical telemetry -> Trade Journey and loop-run PostgreSQL projector.

The projector consumes committed ``telemetry_events`` rows by the monotonic
``ingested_seq`` assigned by Postgres. It updates durable projection tables and
receipts via ``ProjectionStore`` transactions. Legacy JSON files and file-based
writer/read models are retired.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable, Iterable, Mapping, Sequence

from services.trade_journey.correlation_envelope import (
    CorrelationEnvelopeError,
    validate_envelope,
)
from services.trade_journey.lifecycle_noop_order import (
    PAPER_FUTURES_TERMINAL_NONFILL_EVENT_TYPES,
    is_noop_order,
    is_paper_futures_terminal_nonfill,
    is_sell_without_holdings_rejection,
)
from services.trade_journey.incremental_materializer import IncrementalLifecycleMaterializer
from services.trade_journey.materializer import (
    IDENTIFIER_FIELDS,
    TERMINAL_STATUSES,
    identity_summary,
    JourneyMaterializer,
)
from services.trade_journey.telemetry_rows import decode_event_payload
from services.trade_journey.projection_store import (
    DEFAULT_RECEIPT_PRUNE_BATCH_SIZE,
    DEFAULT_RECEIPT_PRUNE_INTERVAL_SECONDS,
    DEFAULT_RECEIPT_PRUNE_MAX_BATCHES_PER_RUN,
    DEFAULT_RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS,
    RECEIPT_PRUNE_BATCH_SIZE_ENV,
    RECEIPT_PRUNE_ENABLED_ENV,
    RECEIPT_PRUNE_INTERVAL_SECONDS_ENV,
    RECEIPT_PRUNE_MAX_BATCHES_ENV,
    RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS_ENV,
    BatchProjectionMutation,
    EventReceiptRow,
    IdentityLinkRow,
    JourneyRow,
    JourneyStageRow,
    LoopRunRow,
    NonLifecycleReceiptPruneJob,
    ProjectionStore,
    QuarantineRow,
    ReceiptPruneRunResult,
    prune_non_lifecycle_receipts_on_connection,
    run_non_lifecycle_receipt_prune,
)


JOURNEY_STORE_SCHEMA = "pantheon.trade-journey-projection.v1"
LOOP_STORE_SCHEMA = "pantheon.loop-run-projection.v1"
PROJECTION_MODES = frozenset({"live", "recovery", "backfill", "replay"})

DEFAULT_CHANNEL = "pantheon_lifecycle_events"
DEFAULT_SOURCE_STARTUP_TIMEOUT_SECONDS = 10.0
DEFAULT_SOURCE_TIMEOUT_SECONDS = 10.0
DEFAULT_PROJECTION_TIMEOUT_SECONDS = 10.0
RELATIONAL_WRITER_BACKEND_ENV = "LIFECYCLE_PROJECTOR_WRITER_BACKEND"
RELATIONAL_WRITER_DSN_ENV = "LIFECYCLE_PROJECTOR_PROJECTION_DSN"
RELATIONAL_WRITER_SCHEMA_ENV = "LIFECYCLE_PROJECTOR_PROJECTION_SCHEMA"
RELATIONAL_WRITER_BACKEND_SHADOW = "shadow"
RELATIONAL_WRITER_DEFAULT_SCHEMA = "trade_journey_projection"
RELATIONAL_CONTROLLER_ID = "canonical-lifecycle-projector"
RELATIONAL_CONTROLLER_TENANT_SCOPE = "*"
RELATIONAL_CONTROLLER_ENVIRONMENT_SCOPE = "*"
CONTROLLER_HEARTBEAT_SECONDS = 30.0
CONTAINER_HEALTH_FILE = Path("/tmp/lifecycle-projector.health")
CONTAINER_HEALTH_WRITE_SECONDS = 5.0

LIFECYCLE_EVENT_TYPES = frozenset(
    {
        "trade_journey_fixture",
        "signal_generation",
        "trade_decision",
        "risk_evaluation",
        "paper_order_simulated",
        "paper_futures_settled",
        "paper_margin_call",
        "paper_forced_liquidation",
        "order_submitted",
        "order_accepted",
        "order_partially_filled",
        "paper_fill_simulated",
        "fill_received",
        "order_filled",
        "order_rejection",
        "order_rejection_simulated",
        "order_canceled",
        "order_cancelled",
        "position_snapshot",
        "position_snapshot_received",
        "broker_position_snapshot",
        "reconciliation_completed",
        "reconciliation_failed",
    }
)
LIFECYCLE_EVENT_TYPE_QUERY = tuple(sorted(LIFECYCLE_EVENT_TYPES))

FIXTURE_EVENT_TYPE = "trade_journey_fixture"
FIXTURE_SCHEMA_VERSION = "pantheon.trade-journey-fixture.v1"
FIXTURE_SOURCE = "tj_e2e_012_hosted_seed_v3"
FIXTURE_TENANT_ID = "tenant-dev"
FIXTURE_STAGES = frozenset(
    {
        "signal_generation",
        "trade_decision",
        "promotion_decision",
        "risk_evaluation",
        "order_submission",
        "broker_acknowledgement",
        "fill_management",
        "ledger_booking",
        "reconciliation",
    }
)
FIXTURE_PASSTHROUGH_FIELDS = frozenset(
    {
        "account_id",
        "artifact_version",
        "binding_version",
        "broker_order_id",
        "broker_trade_id",
        "capital_account_id",
        "causation_id",
        "client_order_id",
        "decision_id",
        "due_at",
        "event_type",
        "evidence_refs",
        "failing_check",
        "fill_id",
        "filled_quantity",
        "graph_edges",
        "human_inbox_ref",
        "incident_id",
        "input_refs",
        "next_action",
        "order_id",
        "order_state",
        "owner_role",
        "parent_order_id",
        "persona_id",
        "persona_version",
        "policy_refs",
        "policy_version",
        "price",
        "quantity",
        "reason_code",
        "recorded_at",
        "replaced_order_id",
        "remaining_quantity",
        "remediation_ref",
        "research_journey_id",
        "return_url",
        "signal_id",
        "source_ref",
        "source_status",
        "source_unavailable",
        "strategy_id",
        "strategy_lifecycle_id",
        "strategy_version",
        "summary",
        "unavailable_sources",
        "unfilled_quantity",
        "variance",
    }
)

STABLE_IDENTITY_FIELDS = (
    "tenant_id",
    "environment",
    "journey_id",
    "run_id",
    "loop_run_id",
    "signal_id",
    "strategy_id",
    "runtime_id",
    "binding_id",
    "capital_pool_id",
    "persona_id",
    "persona_capital_binding_id",
    "artifact_id",
    "artifact_version",
    "plan_id",
    "trace_id",
)

_PASSTHROUGH_FIELDS = (
    "decision_id",
    "risk_decision_id",
    "client_order_id",
    "order_id",
    "broker_order_id",
    "fill_id",
    "broker_trade_id",
    "ledger_entry_id",
    "reconciliation_id",
    "symbol",
    "side",
    "quantity",
    "price",
    "reason_detail",
    "expression_reason_code",
    "resized_at_submission",
    "resize_reason",
    "original_quantity",
    "resized_quantity",
)


logger = logging.getLogger(__name__)


_EXPRESSION_REASON_CODES = frozenset(
    {"long_cash", "long_lever", "short_via_future", "close_leg"}
)
_CASH_MARGIN_REJECT_REASONS = frozenset(
    {"insufficient_cash", "insufficient_buying_power", "insufficient_initial_margin"}
)
_POSITION_REJECT_REASONS = frozenset(
    {"insufficient_position", "sell_without_holdings"}
)
_AT_TARGET_NO_TRADE_REASON = "already_at_target"
_NO_TRADE_AT_SUBMISSION_STATUS = "no_trade_at_submission"
_AT_TARGET_NO_TRADE_NUMERIC_EVIDENCE_KEYS = (
    "target_notional",
    "existing_same_direction_exposure",
    "existing_same_direction_weight",
)
_AT_TARGET_NO_TRADE_MAX_CAPS = 8
_AT_TARGET_NO_TRADE_MAX_CAP_CHARS = 64
_AT_TARGET_NO_TRADE_MAX_DETAIL_BYTES = 512
_CONTRADICTORY_NONFILL_ID_FIELDS = (
    "broker_order_id",
    "fill_id",
    "broker_trade_id",
    "ledger_entry_id",
    "reconciliation_id",
)


class LifecycleProjectionError(RuntimeError):
    """Base error for projection failures that must fail closed."""


class ConflictingLifecycleEvent(LifecycleProjectionError):
    """An existing canonical event id was reused with different content."""


class InvalidLifecycleEvent(LifecycleProjectionError):
    """A lifecycle event lacks canonical identity or ordering evidence."""


@dataclass(frozen=True)
class ProjectionResult:
    checkpoint: int
    accepted: int
    duplicates: int
    ignored: int
    quarantined: int
    journey_count: int
    loop_run_count: int
    generation: int
    mode: str


@asynccontextmanager
async def _source_writer_fence(conn: Any, *, timeout: float, table: str):
    """Serialize source snapshots against the canonical telemetry writer."""
    transaction = getattr(conn, "transaction", None)
    if not callable(transaction):
        # Lightweight test doubles may omit transaction support; real asyncpg
        # connections always provide it and must take the transaction lock.
        yield
        return
    async with transaction():
        execute = getattr(conn, "execute", None)
        if callable(execute):
            await asyncio.wait_for(
                execute("SELECT pg_advisory_xact_lock(hashtext($1))", table),
                timeout=timeout,
            )
        yield


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


def _parse_iso(value: Any) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise InvalidLifecycleEvent(f"invalid timezone-aware timestamp: {value!r}")
        return value.astimezone(timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise InvalidLifecycleEvent(f"invalid timezone-aware timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise InvalidLifecycleEvent(f"invalid timezone-aware timestamp: {value!r}")
    return parsed.astimezone(timezone.utc)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _clean(value: Any) -> Any:
    return None if value in (None, "", [], {}) else value


def _first(*values: Any) -> Any:
    for value in values:
        cleaned = _clean(value)
        if cleaned is not None:
            return cleaned
    return None


def _finite_number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value):
            return None
    except OverflowError:
        return None
    return 0.0 if isinstance(value, float) and value == 0.0 else value


def _reject_reason(source: Mapping[str, Any], metadata: Mapping[str, Any]) -> str | None:
    for reason in (source.get("reject_reason"), metadata.get("reject_reason")):
        if isinstance(reason, str) and reason.strip():
            return reason.strip()
    return None


def _explicit_noop_reason(source: Mapping[str, Any], metadata: Mapping[str, Any]) -> Any:
    noop = _first(source.get("noop_reason"), metadata.get("noop_reason"))
    filtered = _first(source.get("filter_reason"), metadata.get("filter_reason"))
    code = _first(source.get("reason_code"), metadata.get("reason_code"))
    # Older executors stamped every HOLD with hold_signal, including NoTrade
    # decisions. Only specific non-trade causes displace a genuine strategy HOLD.
    if noop == "hold_signal":
        if filtered is not None:
            return filtered
        if code in (
            "candidates_unavailable",
            "no_feasible_instrument",
            "instrument_not_in_candidates",
            _AT_TARGET_NO_TRADE_REASON,
        ):
            return code
    return _first(noop, filtered, code)


def _is_at_target_no_trade_with_sizing_evidence(
    source: Mapping[str, Any], metadata: Mapping[str, Any]
) -> bool:
    if source.get("event_type") != "paper_order_simulated":
        return False
    broker_status = str(
        _first(
            source.get("broker_submission_status"),
            metadata.get("broker_submission_status"),
        )
        or ""
    ).strip()
    if broker_status != _NO_TRADE_AT_SUBMISSION_STATUS:
        return False
    if str(metadata.get("reason_code") or "").strip() != _AT_TARGET_NO_TRADE_REASON:
        return False
    effective_reason = str(_explicit_noop_reason(source, metadata) or "").strip()
    if effective_reason != _AT_TARGET_NO_TRADE_REASON:
        return False
    if not isinstance(metadata.get("no_trade_sizing_evidence"), Mapping):
        return False
    if not is_noop_order(source, metadata):
        return False
    metrics_map = (
        source.get("metrics") if isinstance(source.get("metrics"), Mapping) else {}
    )
    for id_field in _CONTRADICTORY_NONFILL_ID_FIELDS:
        if (
            _first(
                source.get(id_field),
                metadata.get(id_field),
                metrics_map.get(id_field),
            )
            is not None
        ):
            return False
    return True


def _at_target_no_trade_reason_detail(
    metadata: Mapping[str, Any],
) -> dict[str, Any] | None:
    evidence = metadata.get("no_trade_sizing_evidence")
    if not isinstance(evidence, Mapping):
        return None
    detail: dict[str, Any] = {}
    for key in _AT_TARGET_NO_TRADE_NUMERIC_EVIDENCE_KEYS:
        num = _finite_number(evidence.get(key))
        if num is not None:
            detail[key] = num
    raw_caps = evidence.get("also_zero_caps")
    if isinstance(raw_caps, (list, tuple)):
        caps: list[str] = []
        for item in raw_caps:
            if not isinstance(item, str):
                continue
            cleaned = item.strip()
            if not cleaned:
                continue
            caps.append(cleaned[:_AT_TARGET_NO_TRADE_MAX_CAP_CHARS])
            if len(caps) >= _AT_TARGET_NO_TRADE_MAX_CAPS:
                break
        detail["also_zero_caps"] = caps
    requested = _finite_number(metadata.get("requested_quantity"))
    if requested is not None:
        detail["requested_quantity"] = requested
    if not detail:
        return None

    def _encoded_size(payload: Mapping[str, Any]) -> int:
        return max(
            len(_canonical_json(payload).encode("utf-8")),
            len(json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")),
            len(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")),
        )

    if _encoded_size(detail) > _AT_TARGET_NO_TRADE_MAX_DETAIL_BYTES:
        caps_list = detail.get("also_zero_caps")
        if isinstance(caps_list, list):
            while (
                caps_list
                and _encoded_size(detail) > _AT_TARGET_NO_TRADE_MAX_DETAIL_BYTES
            ):
                caps_list.pop()
            if (
                not caps_list
                and _encoded_size(detail) > _AT_TARGET_NO_TRADE_MAX_DETAIL_BYTES
            ):
                detail.pop("also_zero_caps", None)
        for drop_key in (
            "requested_quantity",
            "existing_same_direction_weight",
            "existing_same_direction_exposure",
            "target_notional",
        ):
            if _encoded_size(detail) <= _AT_TARGET_NO_TRADE_MAX_DETAIL_BYTES:
                break
            detail.pop(drop_key, None)
    return detail or None


def _stage_status(value: Any) -> str:
    token = str(value or "unknown").strip().lower()
    if token == "expired_no_price":
        return "expired"
    if token in {"ok", "accepted", "submitted", "filled", "resolved", "complete", "completed", "succeeded"}:
        return "succeeded"
    if token in {"partial", "partially_filled", "partially_succeeded"}:
        return "partially_succeeded"
    if token in {"rejected", "failed", "error"}:
        return "failed"
    if token in {"cancelled", "canceled"}:
        return "cancelled"
    if token in {"noop", "no_order", "not_submitted", "skipped"}:
        return "skipped"
    return token


class RelationalLifecycleProjector:
    """Canonical bounded relational lifecycle projector.

    Durable cursor, receipts, quarantines, aggregate summaries, and controller
    revision all live in the PostgreSQL projection schema and are committed by
    atomic ``ProjectionStore`` transactions. Legacy JSON file-based generation and
    read-model paths are retired.
    """

    def __init__(
        self,
        store: ProjectionStore,
        *,
        deployment_sha: str = "unknown",
        clock: Callable[[], str] = _utc_now,
        controller_id: str = RELATIONAL_CONTROLLER_ID,
        tenant_scope: str = RELATIONAL_CONTROLLER_TENANT_SCOPE,
        environment_scope: str = RELATIONAL_CONTROLLER_ENVIRONMENT_SCOPE,
        persist_non_lifecycle_receipts: bool = False,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self.deployment_sha = str(deployment_sha or "unknown")
        self.clock = clock
        self._monotonic_clock = monotonic_clock
        self._last_controller_write: float | None = None
        self.controller_id = str(controller_id)
        self.tenant_scope = str(tenant_scope)
        self.environment_scope = str(environment_scope)
        self.persist_non_lifecycle_receipts = bool(persist_non_lifecycle_receipts)
        self._controller_state = self.store.get_controller_state(
            self.controller_id, self.tenant_scope, self.environment_scope
        )
        self._materializer = IncrementalLifecycleMaterializer(
            journey_events_fn=self._journey_events
        )

    @property
    def checkpoint(self) -> int:
        return int(self._controller().checkpoint_seq)

    @property
    def controller(self) -> dict[str, Any]:
        state = self._controller()
        return {
            "controller_id": state.controller_id,
            "checkpoint": state.checkpoint_seq,
            "source_high_watermark": state.source_high_watermark,
            "backlog": state.backlog_count,
            "generation": state.projection_revision,
            "deployment_sha": state.deployment_sha,
            "mode": state.mode,
            "status": state.status,
            "accepted_live": state.accepted_live,
            "quarantine_count": state.unresolved_quarantine_count,
            "last_error": state.last_error_message or None,
        }

    def _controller(self):
        if self._controller_state is None:
            from services.trade_journey.projection_store import ControllerStateRow

            return ControllerStateRow(
                controller_id=self.controller_id,
                tenant_scope=self.tenant_scope,
                environment_scope=self.environment_scope,
                checkpoint_seq=0,
                source_high_watermark=0,
                backlog_count=0,
                projection_revision=0,
                deployment_sha=self.deployment_sha,
                mode="recovery",
                status="initializing",
                accepted_live=False,
            )
        return self._controller_state

    @staticmethod
    def _row_event_id(row: Mapping[str, Any]) -> str:
        payload = row.get("payload")
        candidate = row.get("event_id")
        if candidate in (None, "") and isinstance(payload, Mapping):
            candidate = payload.get("event_id")
        value = str(candidate or "").strip()
        if not value:
            raise InvalidLifecycleEvent("source row missing event_id")
        return value

    @staticmethod
    def _row_event_type(row: Mapping[str, Any]) -> str:
        payload = row.get("payload")
        candidate = row.get("event_type")
        if candidate in (None, "") and isinstance(payload, Mapping):
            candidate = payload.get("event_type")
        return str(candidate or "unknown")

    def _row_fingerprint(self, row: Mapping[str, Any], event: Mapping[str, Any] | None) -> str:
        if event is not None:
            return _fingerprint(
                {
                    "event_id": event.get("event_id"),
                    "event_type": event.get("event_type"),
                    "created_at": event.get("created_at"),
                    "payload": event,
                }
            )
        return _fingerprint(
            {
                "event_id": self._row_event_id(row),
                "event_type": self._row_event_type(row),
                "created_at": row.get("created_at"),
                "payload": row.get("payload"),
            }
        )

    def _receipt(
        self,
        *,
        event_id: str,
        ingested_seq: int,
        fingerprint: str,
        source_event_type: str,
        created_at: datetime,
        disposition: str,
        identity: Mapping[str, str] | None = None,
    ) -> EventReceiptRow:
        identity = identity or {}
        return EventReceiptRow(
            event_id=event_id,
            ingested_seq=ingested_seq,
            fingerprint=fingerprint,
            tenant_id=str(identity.get("tenant_id") or ""),
            environment=str(identity.get("environment") or ""),
            journey_id=str(identity.get("journey_id") or ""),
            loop_run_id=str(identity.get("loop_run_id") or ""),
            source_event_type=source_event_type,
            created_at=created_at,
            disposition=disposition,
            projection_revision=0,
        )

    def _hydrate_materializer(
        self, entries: Sequence[Mapping[str, Any]]
    ) -> IncrementalLifecycleMaterializer:
        materializer = IncrementalLifecycleMaterializer(
            journey_events_fn=self._journey_events
        )
        affected = {
            (
                str(entry["identity"]["tenant_id"]),
                str(entry["identity"]["environment"]),
                str(entry["identity"]["journey_id"]),
            )
            for entry in entries
        }
        affected_keys = tuple(sorted(affected))
        prior_events = self.store.load_journey_stage_events_bulk(affected_keys)
        for tenant_id, environment, journey_id in affected_keys:
            materializer.hydrate_aggregate(
                journey_id,
                prior_events[(tenant_id, environment, journey_id)],
            )
        materializer.reset_stats()
        return materializer

    def _prefetch_identity_bindings(
        self,
        records: Sequence[Mapping[str, Any]],
        known_receipts: Mapping[str, EventReceiptRow],
    ) -> dict[tuple[str, str, str, str], str | None]:
        # Identity links are written only in the final batch transaction. Read
        # the initial bindings once; _superseded_retry_journey still establishes
        # provisional bindings in source order, including replacing cached misses.
        keys: set[tuple[str, str, str, str]] = set()
        for row in records:
            if self._row_event_id(row) in known_receipts:
                continue
            try:
                event = self._source_event(row)
                if event["event_type"] not in LIFECYCLE_EVENT_TYPES:
                    continue
                self._validate_fixture_event(event)
                identity = self._identity(event)
                self._sequence_no(event)
            except InvalidLifecycleEvent:
                # The main pass retains the existing receipt/quarantine behavior.
                continue
            metadata = event.get("metadata") if isinstance(event.get("metadata"), Mapping) else {}
            if _first(event.get("fill_id"), metadata.get("fill_id")) is not None:
                continue
            decision_id = _first(event.get("decision_id"), metadata.get("decision_id"))
            if decision_id is None and not is_noop_order(event, metadata):
                continue
            scope = (identity["tenant_id"], identity["environment"])
            keys.update(
                (*scope, identifier_type, identity[identifier_type])
                for identifier_type in ("signal_id", "run_id")
            )
            if decision_id is not None:
                keys.add((*scope, "decision_id", str(decision_id)))
        return self.store.resolve_identities(tuple(keys))

    def _bound_journey(
        self,
        bindings: dict[tuple[str, str, str, str], str | None],
        identity: Mapping[str, Any],
        identifier_type: str,
        value: str,
    ) -> str | None:
        key = (
            str(identity["tenant_id"]),
            str(identity["environment"]),
            identifier_type,
            value,
        )
        return bindings[key]

    def _superseded_retry_journey(
        self,
        event: Mapping[str, Any],
        identity: Mapping[str, str],
        bindings: dict[tuple[str, str, str, str], str | None],
    ) -> str | None:
        """Return the canonical journey when this event belongs to a retry journey.

        A retry reuses the decision, signal and run identifiers on a new
        journey for ``signal_generation``, ``trade_decision``, and no-op
        ``paper_order_simulated`` child events (which omit ``decision_id``).
        Downstream execution stages, positive fills, differing signal/run, or
        another tenant/environment are genuine conflicts and are left to the
        store's identity-link rejection.
        """
        journey_id = identity["journey_id"]
        scope = (identity["tenant_id"], identity["environment"])
        metadata = event.get("metadata") if isinstance(event.get("metadata"), Mapping) else {}
        if _first(event.get("fill_id"), metadata.get("fill_id")) is not None:
            return None
        decision_id = _first(event.get("decision_id"), metadata.get("decision_id"))
        if decision_id is None:
            if not is_noop_order(event, metadata):
                return None
            bound = {
                self._bound_journey(bindings, identity, identifier_type, identity[identifier_type])
                for identifier_type in ("signal_id", "run_id")
            }
            if len(bound) != 1:
                return None
            (canonical,) = bound
            if canonical is None or canonical == journey_id:
                return None
            return canonical
        decision_id = str(decision_id)
        decision_journey = self._bound_journey(
            bindings, identity, "decision_id", decision_id
        )
        if decision_journey is None:
            # First sighting in this batch or store: it becomes canonical.
            for identifier_type, value in (
                ("decision_id", decision_id),
                ("signal_id", identity["signal_id"]),
                ("run_id", identity["run_id"]),
            ):
                if self._bound_journey(bindings, identity, identifier_type, value) is None:
                    bindings[(*scope, identifier_type, value)] = journey_id
            return None
        if decision_journey == journey_id:
            return None
        event_type = str(event.get("event_type") or "")
        if event_type not in {"signal_generation", "trade_decision"} and not is_noop_order(
            event, metadata
        ):
            return None
        for identifier_type in ("signal_id", "run_id"):
            bound_journey = self._bound_journey(
                bindings, identity, identifier_type, identity[identifier_type]
            )
            if bound_journey != decision_journey:
                return None
        return decision_journey

    @staticmethod
    def _identity_links_for_aggregate(agg: Any) -> list[IdentityLinkRow]:
        observations: dict[tuple[str, str], list[tuple[int, datetime]]] = {}
        for event in agg.journey_events:
            occurred_at = _parse_iso(event.get("occurred_at"))
            source_offset = int(event.get("source_offset") or 0)
            if source_offset <= 0:
                continue
            values: dict[str, Any] = {
                "journey_id": event.get("journey_id"),
                "run_id": event.get("run_id"),
                "loop_run_id": event.get("loop_run_id"),
                "signal_id": event.get("signal_id"),
                "strategy_id": event.get("strategy_id"),
                "runtime_id": event.get("runtime_id"),
                "binding_id": event.get("binding_id"),
                "capital_pool_id": event.get("capital_pool_id"),
                "persona_id": event.get("persona_id"),
                "persona_capital_binding_id": event.get("persona_capital_binding_id"),
                "artifact_id": event.get("artifact_id"),
                "artifact_version": event.get("artifact_version"),
                "plan_id": event.get("plan_id"),
                "trace_id": event.get("trace_id"),
            }
            values.update(
                {
                    identifier: event.get(identifier)
                    for identifier in IDENTIFIER_FIELDS
                }
            )
            for identifier_type, value in values.items():
                if isinstance(value, str) and value:
                    observations.setdefault((identifier_type, value), []).append(
                        (source_offset, occurred_at)
                    )
        links: list[IdentityLinkRow] = []
        for (identifier_type, identifier_value), values in sorted(observations.items()):
            links.append(
                IdentityLinkRow(
                    tenant_id=agg.tenant_id,
                    environment=agg.environment,
                    identifier_type=identifier_type,
                    identifier_value=identifier_value,
                    journey_id=agg.journey_id,
                    first_ingested_seq=min(value[0] for value in values),
                    last_ingested_seq=max(value[0] for value in values),
                    first_occurred_at=min(value[1] for value in values),
                    last_occurred_at=max(value[1] for value in values),
                )
            )
        return links

    def _aggregate_mutations(
        self,
        staged: Mapping[str, Any],
        entries: Sequence[Mapping[str, Any]],
        *,
        mode: str,
        accepted_live: bool,
    ) -> tuple[list[IdentityLinkRow], list[JourneyRow], list[JourneyStageRow], list[LoopRunRow]]:
        entries_by_event_id = {
            str(entry["event"]["event_id"]): entry for entry in entries
        }
        identity_links: list[IdentityLinkRow] = []
        journeys: list[JourneyRow] = []
        stages: list[JourneyStageRow] = []
        loop_runs: list[LoopRunRow] = []
        for journey_id, agg in sorted(staged.items()):
            source_event_ids = {
                str(entry["event"]["event_id"])
                for entry in entries
                if str(entry["identity"]["journey_id"]) == journey_id
            }
            if not source_event_ids:
                continue
            identity_links.extend(self._identity_links_for_aggregate(agg))
            reducer = JourneyMaterializer(as_of=datetime.now(timezone.utc))
            reducer.rebuild(agg.journey_events)
            projection = reducer.get(
                journey_id, tenant_id=agg.tenant_id, environment=agg.environment
            )
            if projection is None:
                continue
            snapshot = projection.snapshot
            journeys.append(
                JourneyRow(
                    tenant_id=agg.tenant_id,
                    environment=agg.environment,
                    journey_id=journey_id,
                    status=str(snapshot.get("status") or "incomplete"),
                    stage_coverage=dict(snapshot.get("stages") or {}),
                    is_terminal=str(snapshot.get("status") or "") in TERMINAL_STATUSES,
                    first_occurred_at=_parse_iso(snapshot["created_at"]),
                    last_occurred_at=_parse_iso(snapshot["updated_at"]),
                    first_ingested_seq=min(
                        int(event.get("source_offset") or 0)
                        for event in agg.journey_events
                        if int(event.get("source_offset") or 0) > 0
                    ),
                    last_ingested_seq=max(
                        int(event.get("source_offset") or 0)
                        for event in agg.journey_events
                    ),
                    current_identity_summary=identity_summary(agg.identity, snapshot.get("identifiers")),
                    evidence_summary={
                        "event_count": len(agg.journey_events),
                        "stage_event_ids": [
                            event.get("event_id") for event in projection.timeline
                        ],
                    },
                    diagnostic_summary={"diagnostics": projection.diagnostics},
                    loop_run_id=str(agg.identity.get("loop_run_id") or ""),
                )
            )
            for stage_event in agg.journey_events:
                canonical_event_id = str(stage_event.get("canonical_event_id") or "")
                if canonical_event_id not in source_event_ids:
                    continue
                entry = entries_by_event_id[canonical_event_id]
                source_sequence = int(stage_event.get("source_sequence_no") or 0)
                stage_sequence = int(stage_event.get("sequence_no") or 0)
                evidence_refs = stage_event.get("evidence_refs")
                stages.append(
                    JourneyStageRow(
                        tenant_id=agg.tenant_id,
                        environment=agg.environment,
                        journey_id=journey_id,
                        source_event_id=canonical_event_id,
                        stage_name=str(stage_event.get("stage") or ""),
                        stage_status=str(stage_event.get("stage_status") or "unknown"),
                        stage_ordinal=max(0, stage_sequence - source_sequence * 100),
                        source_ingested_seq=int(stage_event.get("source_offset") or 0),
                        event_sequence=source_sequence,
                        occurred_at=_parse_iso(stage_event["occurred_at"]),
                        contract_fields=dict(stage_event),
                        evidence_references=(
                            list(evidence_refs)
                            if isinstance(evidence_refs, list)
                            else []
                        ),
                        fingerprint=_fingerprint(
                            {
                                "canonical_fingerprint": entry["fingerprint"],
                                "stage": stage_event.get("stage"),
                            }
                        ),
                    )
                )
            if agg.loop_record:
                loop_record = dict(agg.loop_record)
                freshness = {
                    "mode": mode,
                    "accepted_live": accepted_live,
                    "source_modes": loop_record.get("source_modes") or [],
                    "last_source_offset": loop_record.get("last_source_offset"),
                }
                loop_runs.append(
                    LoopRunRow(
                        tenant_id=agg.tenant_id,
                        environment=agg.environment,
                        loop_run_id=str(loop_record["loop_run_id"]),
                        journey_id=journey_id,
                        status=str(loop_record.get("status") or "active"),
                        lifecycle_summary=loop_record,
                        freshness_lineage=freshness,
                        contract_payload=loop_record,
                    )
                )
        return identity_links, journeys, stages, loop_runs

    def _controller_mutation(
        self,
        *,
        source_high_watermark: int,
        mode: str,
        quarantined: int,
        error_message: str = "",
        backlog: int | None = None,
    ) -> BatchProjectionMutation:
        previous = self._controller()
        optimistic_backlog = (
            max(0, int(backlog))
            if backlog is not None
            else max(
                0,
                int(source_high_watermark) - int(previous.checkpoint_seq),
            )
        )
        accepted_live = (
            mode == "live"
            and optimistic_backlog == 0
            and quarantined == 0
            and int(previous.unresolved_quarantine_count) == 0
            and not error_message
        )
        status = (
            "failed"
            if error_message
            else "degraded"
            if quarantined or int(previous.unresolved_quarantine_count) > 0
            else "ready"
            if accepted_live
            else "recovering"
            if mode == "recovery" or optimistic_backlog
            else "repair_only"
        )
        return BatchProjectionMutation(
            source_high_watermark=max(0, int(source_high_watermark)),
            backlog_count=optimistic_backlog,
            mode=mode,
            status=status,
            accepted_live=accepted_live,
            deployment_sha=self.deployment_sha,
            error_message=error_message,
        )

    @staticmethod
    def _validate_fixture_event(event: Mapping[str, Any]) -> None:
        if event.get("event_type") != FIXTURE_EVENT_TYPE:
            return
        if os.getenv("PANTHEON_TJ_E2E_FIXTURE_INGEST_ENABLED", "").lower() != "true":
            raise InvalidLifecycleEvent("dev fixture projection is disabled")
        metadata = event.get("metadata")
        envelope = event.get("correlation_envelope")
        if not isinstance(metadata, Mapping) or not isinstance(envelope, Mapping):
            raise InvalidLifecycleEvent("dev fixture metadata and correlation envelope are required")
        if (
            metadata.get("fixture_schema_version") != FIXTURE_SCHEMA_VERSION
            or metadata.get("fixture_source") != FIXTURE_SOURCE
            or metadata.get("fixture_scope") != "dev-only"
            or envelope.get("tenant_id") != FIXTURE_TENANT_ID
        ):
            raise InvalidLifecycleEvent("dev fixture scope is invalid")
        if metadata.get("fixture_stage") not in FIXTURE_STAGES:
            raise InvalidLifecycleEvent("dev fixture stage is invalid")
        if not str(metadata.get("fixture_stage_status") or "").strip():
            raise InvalidLifecycleEvent("dev fixture stage status is required")
        _parse_iso(metadata.get("fixture_occurred_at"))
        _parse_iso(metadata.get("fixture_recorded_at"))
        if not isinstance(metadata.get("fixture_payload"), Mapping):
            raise InvalidLifecycleEvent("dev fixture payload must be an object")

    @staticmethod
    def _source_event(row: Mapping[str, Any]) -> dict[str, Any]:
        payload = row.get("payload")
        event = dict(payload) if isinstance(payload, Mapping) else dict(row)
        for field in ("event_id", "event_type", "created_at"):
            row_value = _clean(row.get(field))
            event_value = _clean(event.get(field))
            if row_value is not None and event_value is not None:
                if field == "created_at":
                    if _parse_iso(row_value) != _parse_iso(event_value):
                        raise InvalidLifecycleEvent(f"source row/payload {field} mismatch")
                elif str(row_value) != str(event_value):
                    raise InvalidLifecycleEvent(f"source row/payload {field} mismatch")
            if event_value is None and row_value is not None:
                event[field] = row_value
            if _clean(event.get(field)) is None:
                raise InvalidLifecycleEvent(f"source event missing {field}")
        _parse_iso(event["created_at"])
        return event

    @staticmethod
    def _sequence_no(event: Mapping[str, Any]) -> int:
        metadata = event.get("metadata") if isinstance(event.get("metadata"), Mapping) else {}
        raw = _first(event.get("sequence_no"), metadata.get("sequence_no"))
        if isinstance(raw, bool):
            raise InvalidLifecycleEvent("sequence_no must be a positive integer")
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise InvalidLifecycleEvent("sequence_no must be a positive integer") from exc
        if value < 1:
            raise InvalidLifecycleEvent("sequence_no must be a positive integer")
        return value

    @staticmethod
    def _identity(event: Mapping[str, Any]) -> dict[str, str]:
        metadata = event.get("metadata") if isinstance(event.get("metadata"), Mapping) else {}
        authority = event.get("authority_refs") if isinstance(event.get("authority_refs"), Mapping) else {}
        target = event.get("target") if isinstance(event.get("target"), Mapping) else {}
        raw_envelope = event.get("correlation_envelope")
        if not isinstance(raw_envelope, Mapping):
            raise InvalidLifecycleEvent("correlation_envelope is required")
        try:
            envelope = validate_envelope(raw_envelope)
        except CorrelationEnvelopeError as exc:
            raise InvalidLifecycleEvent(f"invalid correlation_envelope: {exc}") from exc
        run_id = _first(event.get("run_id"), metadata.get("run_id"))
        identity: dict[str, Any] = {
            "tenant_id": _first(envelope.get("tenant_id"), event.get("tenant_id"), metadata.get("tenant_id")),
            "environment": _first(envelope.get("environment"), event.get("deployment_stage"), event.get("environment")),
            "journey_id": envelope.get("journey_id"),
            "run_id": run_id,
            "loop_run_id": _first(event.get("loop_run_id"), metadata.get("loop_run_id"), f"lr-{run_id}" if run_id else None),
            "signal_id": _first(event.get("signal_id"), metadata.get("signal_id")),
            "strategy_id": _first(target.get("strategy_id"), event.get("strategy_id"), metadata.get("strategy_id")),
            "runtime_id": event.get("runtime_id"),
            "binding_id": event.get("binding_id"),
            "capital_pool_id": event.get("capital_pool_id"),
            "persona_id": _first(authority.get("persona_id"), metadata.get("persona_id"), event.get("persona_id")),
            "persona_capital_binding_id": event.get("persona_capital_binding_id"),
            "artifact_id": event.get("artifact_id"),
            "artifact_version": event.get("artifact_version"),
            "plan_id": _first(event.get("plan_id"), event.get("deployment_plan_id")),
            "trace_id": _first(envelope.get("trace_id"), event.get("trace_id")),
        }
        missing = [field for field in STABLE_IDENTITY_FIELDS if _clean(identity.get(field)) is None]
        if missing:
            raise InvalidLifecycleEvent(
                "canonical lifecycle identity missing: " + ", ".join(missing)
            )
        if str(identity["environment"]) != str(envelope["environment"]):
            raise InvalidLifecycleEvent("environment conflicts with correlation envelope")
        return {field: str(identity[field]) for field in STABLE_IDENTITY_FIELDS}

    @classmethod
    def _journey_events(cls, entry: Mapping[str, Any]) -> list[dict[str, Any]]:
        source = entry["event"]
        identity = entry["identity"]
        specs = cls._stage_specs(source)
        metadata = source.get("metadata") if isinstance(source.get("metadata"), Mapping) else {}
        fixture_payload = (
            metadata.get("fixture_payload")
            if source.get("event_type") == FIXTURE_EVENT_TYPE
            and isinstance(metadata.get("fixture_payload"), Mapping)
            else {}
        )
        occurred_at = (
            metadata.get("fixture_occurred_at")
            if source.get("event_type") == FIXTURE_EVENT_TYPE
            else source["created_at"]
        )
        recorded_at = (
            metadata.get("fixture_recorded_at")
            if source.get("event_type") == FIXTURE_EVENT_TYPE
            else entry.get("ingested_at") or source["created_at"]
        )
        result: list[dict[str, Any]] = []
        for ordinal, (stage, status) in enumerate(specs, start=1):
            event = {
                "event_id": f"{source['event_id']}:{stage}",
                "event_type": fixture_payload.get("event_type") or source["event_type"],
                "journey_id": identity["journey_id"],
                "tenant_id": identity["tenant_id"],
                "environment": identity["environment"],
                "occurred_at": occurred_at,
                "recorded_at": recorded_at,
                "source": f"canonical_telemetry_{entry['source_mode']}",
                "source_mode": entry["source_mode"],
                "accepted_live": bool(entry.get("accepted_live")),
                "canonical_event_id": source["event_id"],
                "source_offset": entry.get("ingested_seq"),
                "source_sequence_no": int(entry["sequence_no"]),
                "sequence_no": int(entry["sequence_no"]) * 100 + ordinal,
                "sequence": int(entry["sequence_no"]) * 100 + ordinal,
                "causal_parent_id": _first(
                    source.get("causal_parent_id"),
                    metadata.get("causal_parent_id"),
                    (source.get("correlation_envelope") or {}).get("causation_event_id"),
                ),
                "stage": stage,
                "stage_status": status,
                "correlation_envelope": source.get("correlation_envelope"),
                **identity,
            }
            metrics_map = (
                source.get("metrics")
                if isinstance(source.get("metrics"), Mapping)
                else {}
            )
            broker_flags = (
                source.get("submitted_to_broker"),
                metadata.get("submitted_to_broker"),
                metrics_map.get("submitted_to_broker"),
            )
            if any(flag is not None and flag is not False for flag in broker_flags):
                submitted_to_broker: bool | None = True
            elif any(flag is False for flag in broker_flags):
                submitted_to_broker = False
            else:
                submitted_to_broker = None
            nonzero_fill_qty: Any = None
            nonzero_generic_qty: Any = None
            has_invalid_qty = False
            invalid_qty_fields: dict[str, Any] = {}
            nonzero_fill_fields: dict[str, Any] = {}
            for qty_field in ("fill_quantity", "filled_quantity", "quantity"):
                for container in (metrics_map, source, metadata):
                    raw_qty = container.get(qty_field)
                    if raw_qty is None:
                        continue
                    if isinstance(raw_qty, bool):
                        has_invalid_qty = True
                        invalid_qty_fields.setdefault(qty_field, raw_qty)
                        continue
                    try:
                        parsed_qty = float(raw_qty)
                    except (TypeError, ValueError):
                        has_invalid_qty = True
                        invalid_qty_fields.setdefault(qty_field, raw_qty)
                        continue
                    if not math.isfinite(parsed_qty):
                        has_invalid_qty = True
                        invalid_qty_fields.setdefault(qty_field, str(raw_qty))
                        continue
                    if parsed_qty != 0.0:
                        normalized_qty = (
                            abs(raw_qty)
                            if isinstance(raw_qty, (int, float))
                            else parsed_qty
                        )
                        if qty_field in ("fill_quantity", "filled_quantity"):
                            nonzero_fill_fields.setdefault(qty_field, normalized_qty)
                            if nonzero_fill_qty is None:
                                nonzero_fill_qty = normalized_qty
                        elif nonzero_generic_qty is None:
                            nonzero_generic_qty = normalized_qty
            contradictory_identifiers = {
                id_field: id_val
                for id_field in (
                    "broker_order_id",
                    "fill_id",
                    "broker_trade_id",
                    "ledger_entry_id",
                    "reconciliation_id",
                )
                if (
                    id_val := _first(
                        source.get(id_field),
                        metadata.get(id_field),
                        metrics_map.get(id_field),
                    )
                )
                is not None
            }
            has_contradictory_fill_or_broker = (
                submitted_to_broker is True
                or nonzero_fill_qty is not None
                or has_invalid_qty
                or bool(contradictory_identifiers)
            )
            is_no_holdings_reject = (
                not has_contradictory_fill_or_broker
                and nonzero_generic_qty is None
                and is_sell_without_holdings_rejection(source, metadata)
            )
            is_noop = (
                not has_contradictory_fill_or_broker
                and nonzero_generic_qty is None
                and is_noop_order(source, metadata)
            )
            explicit_noop_reason = _explicit_noop_reason(source, metadata) if is_noop else None
            is_futures_terminal_nonfill = (
                not has_contradictory_fill_or_broker
                and nonzero_generic_qty is None
                and is_paper_futures_terminal_nonfill(source, metadata)
            )
            is_explicit_no_trade = (
                not is_no_holdings_reject
                and is_noop
                and status == "skipped"
                and (
                    is_futures_terminal_nonfill
                    or str(
                        _first(
                            source.get("decision_status"),
                            metadata.get("decision_status"),
                        )
                        or ""
                    )
                    .strip()
                    .lower()
                    == "no_order"
                    or str(
                        _first(
                            source.get("order_status"),
                            metadata.get("order_status"),
                        )
                        or ""
                    )
                    .strip()
                    .lower()
                    == "not_submitted"
                    or explicit_noop_reason is not None
                )
            )
            for field in _PASSTHROUGH_FIELDS:
                value = _first(
                    source.get(field),
                    metadata.get(field),
                    metrics_map.get(field),
                )
                if value is not None:
                    event[field] = value
            if source.get("event_type") == "reconciliation_failed":
                event["source_event_id"] = str(source["event_id"])
                recon_reason = _first(
                    source.get("reason_code"), metadata.get("reason_code")
                )
                if recon_reason is not None:
                    event["reason_code"] = str(recon_reason)
                recon_missing = _first(
                    source.get("missing_evidence"),
                    metadata.get("missing_evidence"),
                    metrics_map.get("missing_evidence"),
                )
                if recon_missing is not None:
                    event["missing_evidence"] = recon_missing
            if contradictory_identifiers:
                event.update(contradictory_identifiers)
            if submitted_to_broker is not None:
                event["submitted_to_broker"] = submitted_to_broker
            requested_qty = _first(
                source.get("requested_quantity"),
                metadata.get("requested_quantity"),
                metrics_map.get("requested_quantity"),
            )
            if requested_qty is not None:
                event["requested_quantity"] = requested_qty
            holding_qty = _first(
                source.get("holding_quantity"),
                metadata.get("holding_quantity"),
                metrics_map.get("holding_quantity"),
            )
            if holding_qty is not None:
                event["holding_quantity"] = holding_qty
            if is_no_holdings_reject or source.get("event_type") in {
                "order_rejection",
                "order_rejection_simulated",
            }:
                event["source_event_id"] = str(source["event_id"])
                for reject_field in (
                    "risk_status",
                    "risk_gate_evaluated",
                    "order_status",
                    "missing_evidence",
                ):
                    reject_value = _first(
                        source.get(reject_field),
                        metadata.get(reject_field),
                        metrics_map.get(reject_field),
                    )
                    if reject_value is not None:
                        event[reject_field] = reject_value
                raw_reason_candidates = (
                    source.get("reject_reason"),
                    metadata.get("reject_reason"),
                    source.get("risk_reason"),
                    metadata.get("risk_reason"),
                    source.get("reason"),
                    metadata.get("reason"),
                    source.get("broker_submission_status"),
                    metadata.get("broker_submission_status"),
                    source.get("reason_code"),
                    metadata.get("reason_code"),
                )
                for raw_candidate in (
                    source.get("reason_code"),
                    metadata.get("reason_code"),
                    *raw_reason_candidates,
                ):
                    cleaned_candidate = _clean(raw_candidate)
                    if (
                        cleaned_candidate is not None
                        and str(cleaned_candidate) in _EXPRESSION_REASON_CODES
                    ):
                        event["expression_reason_code"] = str(cleaned_candidate)
                        break
                if is_no_holdings_reject:
                    event["reason_code"] = "sell_without_holdings"
                    event["risk_status"] = "rejected"
                    event["submitted_to_broker"] = False
                    event["order_status"] = "not_submitted"
                    event["quantity"] = 0.0
                else:
                    chosen_reason: str | None = None
                    for raw_candidate in raw_reason_candidates:
                        cleaned_candidate = _clean(raw_candidate)
                        if (
                            cleaned_candidate is not None
                            and str(cleaned_candidate) not in _EXPRESSION_REASON_CODES
                        ):
                            chosen_reason = str(cleaned_candidate)
                            break
                    event["reason_code"] = chosen_reason or "reason_not_recorded"
                    if (
                        submitted_to_broker is False
                        and not has_contradictory_fill_or_broker
                    ):
                        event["order_status"] = "not_submitted"
                existing_detail = event.get("reason_detail")
                reason_detail: dict[str, Any] = (
                    dict(existing_detail)
                    if isinstance(existing_detail, Mapping)
                    else {}
                )
                for detail_key in (
                    "required",
                    "available",
                    "limit",
                    "holding_quantity",
                    "requested_quantity",
                ):
                    detail_value = _first(
                        source.get(detail_key),
                        metadata.get(detail_key),
                        metrics_map.get(detail_key),
                        reason_detail.get(detail_key),
                    )
                    if detail_value is not None:
                        reason_detail[detail_key] = detail_value
                if reason_detail:
                    event["reason_detail"] = reason_detail
                missing_evidence: list[str] = []
                if event.get("reason_code") == "reason_not_recorded":
                    missing_evidence.append("reject_reason")
                elif event.get("reason_code") in _CASH_MARGIN_REJECT_REASONS:
                    for req_key in ("required", "available"):
                        if reason_detail.get(req_key) is None:
                            missing_evidence.append(req_key)
                elif (
                    event.get("reason_code") in _POSITION_REJECT_REASONS
                    and not has_contradictory_fill_or_broker
                ):
                    for req_key in ("holding_quantity", "requested_quantity"):
                        if reason_detail.get(req_key) is None:
                            missing_evidence.append(req_key)
                if missing_evidence:
                    event["missing_evidence"] = missing_evidence
            elif is_explicit_no_trade:
                event["reason_code"] = str(
                    _reject_reason(source, metadata)
                    or explicit_noop_reason
                    or _first(
                        source.get("reason"),
                        metadata.get("reason"),
                        source.get("broker_submission_status"),
                        metadata.get("broker_submission_status"),
                    )
                    or (
                        source.get("event_type")
                        if is_futures_terminal_nonfill
                        else None
                    )
                    or "no_order"
                )
                event["decision_status"] = "no_order"
                event["order_status"] = "not_submitted"
                event["risk_status"] = "skipped"
                event["submitted_to_broker"] = False
                event["quantity"] = 0.0
                if (
                    stage == "order_submission"
                    and event["reason_code"] == _AT_TARGET_NO_TRADE_REASON
                    and _is_at_target_no_trade_with_sizing_evidence(source, metadata)
                ):
                    at_target_detail = _at_target_no_trade_reason_detail(metadata)
                    if at_target_detail is not None:
                        event["reason_detail"] = at_target_detail
                    else:
                        event.pop("reason_detail", None)
            elif (
                source.get("event_type") == "trade_decision"
                and not has_contradictory_fill_or_broker
                and _stage_status(metadata.get("decision_status") or "succeeded")
                == "skipped"
            ):
                event["decision_status"] = "no_order"
                decision_reason = _first(
                    _reject_reason(source, metadata),
                    source.get("reason_code"),
                    metadata.get("reason_code"),
                    source.get("noop_reason"),
                    metadata.get("noop_reason"),
                    source.get("reason"),
                    metadata.get("reason"),
                )
                if decision_reason is not None:
                    event["reason_code"] = str(decision_reason)
            if source.get("event_type") == "trade_decision":
                for field in ("decision_status", "decision_day", "target_day", "expires_at", "execution_target_bar_start"):
                    if metadata.get(field) is not None:
                        event[field] = metadata[field]
                if metadata.get("decision_status") == "expired_no_price" and metadata.get("reason_code") is not None:
                    event["reason_code"] = metadata["reason_code"]
            if source.get("event_type") == FIXTURE_EVENT_TYPE:
                for field in FIXTURE_PASSTHROUGH_FIELDS:
                    value = fixture_payload.get(field)
                    if value not in (None, "", [], {}):
                        event[field] = value
            metrics = source.get("metrics") if isinstance(source.get("metrics"), Mapping) else {}
            if "quantity" not in event and stage not in {"signal_generation", "trade_decision"}:
                quantity = _first(metrics.get("fill_quantity"), source.get("position_qty"))
                if quantity is not None:
                    event["quantity"] = abs(quantity) if isinstance(quantity, (int, float)) else quantity
            if (
                not (is_no_holdings_reject or is_explicit_no_trade)
                and event.get("quantity") in (None, 0, 0.0)
            ):
                fallback_qty = (
                    nonzero_generic_qty
                    if stage in {"signal_generation", "trade_decision"}
                    else (
                        nonzero_generic_qty
                        if nonzero_generic_qty is not None
                        else nonzero_fill_qty
                    )
                )
                if fallback_qty is not None:
                    event["quantity"] = fallback_qty
            if nonzero_fill_fields:
                event.update(nonzero_fill_fields)
            if invalid_qty_fields:
                event.update(invalid_qty_fields)
            if "price" not in event and _clean(metrics.get("fill_price")) is not None:
                event["price"] = metrics["fill_price"]
            result.append({key: value for key, value in event.items() if value is not None})
        return result

    @staticmethod
    def _stage_specs(event: Mapping[str, Any]) -> list[tuple[str, str]]:
        event_type = str(event["event_type"])
        metadata = event.get("metadata") if isinstance(event.get("metadata"), Mapping) else {}
        if event_type == FIXTURE_EVENT_TYPE:
            return [
                (
                    str(metadata.get("fixture_stage")),
                    str(metadata.get("fixture_stage_status")),
                )
            ]
        if event_type == "signal_generation":
            return [("signal_generation", "succeeded")]
        if event_type == "trade_decision":
            return [("trade_decision", _stage_status(metadata.get("decision_status") or "succeeded"))]
        if event_type == "risk_evaluation":
            return [("risk_evaluation", _stage_status(metadata.get("risk_status") or "succeeded"))]
        if event_type == "paper_order_simulated":
            if (
                _clean(metadata.get("order_status")) is None
                and _is_at_target_no_trade_with_sizing_evidence(event, metadata)
            ):
                return [("order_submission", "skipped")]
            return [
                ("order_submission", _stage_status(metadata.get("order_status") or "succeeded")),
            ]
        if event_type in PAPER_FUTURES_TERMINAL_NONFILL_EVENT_TYPES:
            order_stage_status = _stage_status(metadata.get("order_status") or "skipped")
            if order_stage_status == "skipped" and is_paper_futures_terminal_nonfill(
                event, metadata
            ):
                return [
                    ("risk_evaluation", _stage_status(metadata.get("risk_status") or "skipped")),
                    ("order_submission", "skipped"),
                ]
            return [("order_submission", order_stage_status)]
        if event_type == "order_submitted":
            return [("order_submission", "succeeded")]
        if event_type == "order_accepted":
            return [("broker_acknowledgement", "succeeded")]
        if event_type == "order_partially_filled":
            return [("fill_management", "partially_succeeded")]
        if event_type in {"paper_fill_simulated", "fill_received", "order_filled"}:
            return [("fill_management", "succeeded")]
        if event_type in {"order_rejection", "order_rejection_simulated"}:
            return [("order_submission", "failed")]
        if event_type in {"order_canceled", "order_cancelled"}:
            return [("fill_management", "cancelled")]
        if event_type in {"position_snapshot", "position_snapshot_received", "broker_position_snapshot"}:
            return [("ledger_booking", "succeeded")]
        if event_type == "reconciliation_completed":
            return [("reconciliation", "succeeded")]
        if event_type == "reconciliation_failed":
            return [("reconciliation", "failed")]
        return []

    def project_records(
        self,
        records: Iterable[Mapping[str, Any]],
        *,
        mode: str,
        source_high_watermark: int | None = None,
        source_frontier_seq: int = 0,
        persist_non_lifecycle_receipts: bool | None = None,
    ) -> ProjectionResult:
        if mode not in PROJECTION_MODES:
            raise ValueError(f"unsupported projection mode: {mode}")
        ordered_records = sorted(
            (dict(record) for record in records),
            key=lambda row: (int(row.get("ingested_seq") or 0), self._row_event_id(row)),
        )
        proven_frontier = int(source_frontier_seq or 0)
        write_non_lifecycle_receipts = (
            bool(persist_non_lifecycle_receipts)
            if persist_non_lifecycle_receipts is not None
            else (self.persist_non_lifecycle_receipts or proven_frontier <= 0)
        )
        source_high = max(
            int(source_high_watermark or 0),
            int(self._controller().source_high_watermark),
            proven_frontier,
        )
        known_receipts = self.store.get_receipts(
            [self._row_event_id(row) for row in ordered_records]
        )
        receipts: list[EventReceiptRow] = []
        quarantines: list[QuarantineRow] = []
        accepted_entries: list[dict[str, Any]] = []
        batch_fingerprints: dict[str, str] = {}
        canonical_bindings = self._prefetch_identity_bindings(ordered_records, known_receipts)
        provisional_retries: dict[tuple[str, str, str], list[tuple[int, dict[str, Any]]]] = {}
        non_retry_journeys: set[tuple[str, str, str]] = set()
        duplicates = ignored = quarantined = 0

        for row in ordered_records:
            sequence = int(row.get("ingested_seq") or 0)
            if sequence <= 0:
                raise InvalidLifecycleEvent("committed source row requires positive ingested_seq")
            source_high = max(source_high, sequence)
            event_id = self._row_event_id(row)
            event: dict[str, Any] | None = None
            try:
                event = self._source_event(row)
                fingerprint = self._row_fingerprint(row, event)
            except InvalidLifecycleEvent as exc:
                fingerprint = self._row_fingerprint(row, None)
                known = known_receipts.get(event_id)
                if known is not None:
                    if known.fingerprint != fingerprint:
                        raise ConflictingLifecycleEvent(
                            f"conflicting canonical event_id: {event_id}"
                        )
                    duplicates += 1
                    continue
                receipts.append(
                    self._receipt(
                        event_id=event_id,
                        ingested_seq=sequence,
                        fingerprint=fingerprint,
                        source_event_type=self._row_event_type(row),
                        created_at=_parse_iso(row.get("created_at") or self.clock()),
                        disposition="quarantined",
                    )
                )
                quarantines.append(
                    QuarantineRow(
                        event_id=event_id,
                        ingested_seq=sequence,
                        reason_code="INVALID_LIFECYCLE_EVENT",
                        reason_detail=str(exc),
                        source_event_type=self._row_event_type(row),
                        fingerprint=fingerprint,
                    )
                )
                quarantined += 1
                continue

            known_fingerprint = batch_fingerprints.get(event_id)
            if known_fingerprint is not None:
                if known_fingerprint != fingerprint:
                    raise ConflictingLifecycleEvent(
                        f"conflicting canonical event_id: {event_id}"
                    )
                duplicates += 1
                continue
            known = known_receipts.get(event_id)
            if known is not None:
                if known.fingerprint != fingerprint:
                    raise ConflictingLifecycleEvent(
                        f"conflicting canonical event_id: {event_id}"
                    )
                duplicates += 1
                continue
            batch_fingerprints[event_id] = fingerprint
            created_at = _parse_iso(event["created_at"])
            if event["event_type"] not in LIFECYCLE_EVENT_TYPES:
                if write_non_lifecycle_receipts:
                    receipts.append(
                        self._receipt(
                            event_id=event_id,
                            ingested_seq=sequence,
                            fingerprint=fingerprint,
                            source_event_type=str(event["event_type"]),
                            created_at=created_at,
                            disposition="ignored",
                        )
                    )
                ignored += 1
                continue
            try:
                self._validate_fixture_event(event)
                identity = self._identity(event)
                source_sequence = self._sequence_no(event)
            except InvalidLifecycleEvent as exc:
                receipts.append(
                    self._receipt(
                        event_id=event_id,
                        ingested_seq=sequence,
                        fingerprint=fingerprint,
                        source_event_type=str(event["event_type"]),
                        created_at=created_at,
                        disposition="quarantined",
                    )
                )
                quarantines.append(
                    QuarantineRow(
                        event_id=event_id,
                        ingested_seq=sequence,
                        reason_code="INVALID_LIFECYCLE_EVENT",
                        reason_detail=str(exc),
                        source_event_type=str(event["event_type"]),
                        fingerprint=fingerprint,
                    )
                )
                quarantined += 1
                continue
            entry = {
                "fingerprint": fingerprint,
                "event": event,
                "identity": identity,
                "sequence_no": source_sequence,
                "ingested_seq": sequence,
                "ingested_at": str(row.get("ingested_at") or self.clock()),
                "source_mode": mode,
                "accepted_live": mode == "live",
            }
            journey_key = (
                identity["tenant_id"],
                identity["environment"],
                identity["journey_id"],
            )
            canonical_journey = (
                None
                if journey_key in non_retry_journeys
                else self._superseded_retry_journey(event, identity, canonical_bindings)
            )
            if canonical_journey is not None:
                # A retry of an already-projected decision minted its own
                # journey. The original journey keeps its identifiers; the
                # source row is retained (receipt) but never rebinds them.
                provisional_retries.setdefault(journey_key, []).append(
                    (len(receipts), entry)
                )
                receipts.append(
                    self._receipt(
                        event_id=event_id,
                        ingested_seq=sequence,
                        fingerprint=fingerprint,
                        source_event_type=str(event["event_type"]),
                        created_at=created_at,
                        disposition="ignored",
                    )
                )
                ignored += 1
                continue
            non_retry_journeys.add(journey_key)
            for receipt_idx, prior_entry in provisional_retries.pop(journey_key, ()):
                ignored -= 1
                accepted_entries.append(prior_entry)
                prior_event = prior_entry["event"]
                receipts[receipt_idx] = self._receipt(
                    event_id=str(prior_event["event_id"]),
                    ingested_seq=int(prior_entry["ingested_seq"]),
                    fingerprint=str(prior_entry["fingerprint"]),
                    source_event_type=str(prior_event["event_type"]),
                    created_at=_parse_iso(prior_event["created_at"]),
                    disposition="applied",
                    identity=prior_entry["identity"],
                )
            accepted_entries.append(entry)
            receipts.append(
                self._receipt(
                    event_id=event_id,
                    ingested_seq=sequence,
                    fingerprint=fingerprint,
                    source_event_type=str(event["event_type"]),
                    created_at=created_at,
                    disposition="applied",
                    identity=identity,
                )
            )

        materializer = self._hydrate_materializer(accepted_entries)
        staged, _affected, accepted, staged_duplicates = materializer.stage_batch(
            accepted_entries,
            journey_events_fn=self._journey_events,
        )
        duplicates += staged_duplicates
        predicted_checkpoint = max(
            int(self._controller().checkpoint_seq),
            max((int(row.get("ingested_seq") or 0) for row in ordered_records), default=0),
            proven_frontier,
        )
        predicted_backlog = max(0, source_high - predicted_checkpoint)
        mutation = self._controller_mutation(
            source_high_watermark=source_high,
            mode=mode,
            quarantined=quarantined,
            backlog=predicted_backlog,
        )
        mutation.source_frontier_seq = int(source_frontier_seq)
        mutation.receipts = receipts
        mutation.quarantines = quarantines
        (
            mutation.identity_links,
            mutation.journeys,
            mutation.stages,
            mutation.loop_runs,
        ) = self._aggregate_mutations(
            staged,
            accepted_entries,
            mode=mode,
            accepted_live=mutation.accepted_live,
        )
        self._controller_state = self.store.execute_batch_transaction(
            self.controller_id,
            self.tenant_scope,
            self.environment_scope,
            mutation,
        )
        self._materializer = materializer
        self._last_controller_write = self._monotonic_clock()
        current = self._controller()
        return ProjectionResult(
            checkpoint=int(current.checkpoint_seq),
            accepted=accepted,
            duplicates=duplicates,
            ignored=ignored,
            quarantined=quarantined,
            journey_count=len(mutation.journeys),
            loop_run_count=len(mutation.loop_runs),
            generation=int(current.projection_revision),
            mode=mode,
        )

    def record_poll(
        self,
        *,
        source_high_watermark: int,
        backlog: int,
        mode: str,
        source_frontier_seq: int = 0,
    ) -> None:
        if mode not in PROJECTION_MODES:
            raise ValueError(f"unsupported projection mode: {mode}")
        mutation = self._controller_mutation(
            source_high_watermark=source_high_watermark,
            mode=mode,
            quarantined=0,
            backlog=backlog,
        )
        mutation.source_frontier_seq = int(source_frontier_seq)
        previous = self._controller()
        unchanged = (
            0 <= int(source_frontier_seq) <= mutation.source_high_watermark
            and int(source_frontier_seq) <= int(previous.checkpoint_seq)
            and max(mutation.source_high_watermark, int(previous.checkpoint_seq))
            == int(previous.source_high_watermark)
            and mutation.backlog_count == int(previous.backlog_count)
            and mutation.mode == previous.mode
            and mutation.status == previous.status
            and mutation.accepted_live == previous.accepted_live
            and mutation.deployment_sha == previous.deployment_sha
            and mutation.error_message == previous.last_error_message
        )
        now = self._monotonic_clock()
        if (
            unchanged
            and self._last_controller_write is not None
            and now - self._last_controller_write < CONTROLLER_HEARTBEAT_SECONDS
        ):
            return
        self._controller_state = self.store.execute_batch_transaction(
            self.controller_id,
            self.tenant_scope,
            self.environment_scope,
            mutation,
        )
        self._last_controller_write = self._monotonic_clock()

    def record_source_failure(self, error: str, *, backlog: int | None = None) -> None:
        previous = self._controller()
        mutation = self._controller_mutation(
            source_high_watermark=int(previous.source_high_watermark),
            mode=str(previous.mode or "recovery"),
            quarantined=0,
            error_message=str(error),
            backlog=backlog,
        )
        self._controller_state = self.store.execute_batch_transaction(
            self.controller_id,
            self.tenant_scope,
            self.environment_scope,
            mutation,
        )
        self._last_controller_write = self._monotonic_clock()


LifecycleProjector = RelationalLifecycleProjector


def _validate_source_timeout(
    value: Any,
    *,
    name: str = "timeout_seconds",
    default: float = DEFAULT_SOURCE_TIMEOUT_SECONDS,
) -> float:
    if value is None:
        return float(default)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return float(default)
        value = stripped
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite positive number (got {value!r})")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite positive number (got {value!r})") from exc
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise ValueError(f"{name} must be a finite positive number (got {value!r})")
    return parsed


class PostgresLifecycleSource:
    """Read the retained lifecycle source window and receive wakeups.

    ``ingested_seq`` is global, but ``telemetry_events`` is retained and may be
    truncated independently of the durable projection. Both the watermark and
    fetch therefore use the same lifecycle-type window; a historical checkpoint
    greater than an empty retained window is valid, not a source rewind.
    """

    def __init__(
        self,
        dsn: str,
        *,
        channel: str = DEFAULT_CHANNEL,
        include_non_lifecycle: bool = False,
        timeout_seconds: float | None = None,
        startup_timeout_seconds: float | None = None,
        table: str = "telemetry_events",
        reuse_connections: bool = False,
    ) -> None:
        table_parts = table.split(".")
        if not table_parts or any(
            not part or not (part[0].isalpha() or part[0] == "_")
            or any(not (char.isalnum() or char == "_") for char in part)
            for part in table_parts
        ):
            raise ValueError(f"invalid Postgres table identifier: {table!r}")
        self.dsn = dsn
        self.table = table
        self.channel = channel
        self.include_non_lifecycle = bool(include_non_lifecycle)
        self.timeout_seconds = _validate_source_timeout(
            timeout_seconds,
            name="timeout_seconds",
            default=DEFAULT_SOURCE_TIMEOUT_SECONDS,
        )
        self.startup_timeout_seconds = _validate_source_timeout(
            startup_timeout_seconds,
            name="startup_timeout_seconds",
            default=DEFAULT_SOURCE_STARTUP_TIMEOUT_SECONDS,
        )
        self._reuse_connections = reuse_connections
        self._reader: Any = None
        self._listener: Any = None
        self._wake = asyncio.Event()
        self.last_frontier_seq = 0

    async def _read_connection(self, timeout: float) -> Any:
        import asyncpg  # type: ignore[import]

        conn = self._reader
        self._reader = None
        if conn is not None and not conn.is_closed():
            return conn
        return await asyncio.wait_for(asyncpg.connect(self.dsn), timeout=timeout)

    async def verify_read_contract(self) -> None:
        loop = asyncio.get_running_loop()
        timeout = self.startup_timeout_seconds
        deadline = loop.time() + timeout
        conn: Any | None = None

        def remaining() -> float:
            return max(0.0, deadline - loop.time())

        try:
            connect_timeout = remaining()
            if connect_timeout <= 0:
                raise TimeoutError("telemetry startup read-contract connect deadline exhausted")
            conn = await self._read_connection(connect_timeout)
            query_timeout = remaining()
            if query_timeout <= 0:
                raise TimeoutError("telemetry startup read-contract query deadline exhausted")
            await asyncio.wait_for(
                conn.fetchrow(
                    f"SELECT ingested_seq, ingested_at FROM {self.table} LIMIT 1"
                ),
                timeout=query_timeout,
            )
        finally:
            if (
                self._reuse_connections and conn is not None and self._reader is None
                and sys.exc_info()[0] is None and remaining() > 0
            ):
                self._reader = conn
                conn = None
            if conn is not None:
                close_timeout = remaining()
                if close_timeout <= 0:
                    self._terminate_connection(conn)
                    if sys.exc_info()[0] is None:
                        raise TimeoutError("telemetry startup read-contract deadline exhausted before close")
                else:
                    try:
                        await asyncio.wait_for(conn.close(), timeout=close_timeout)
                    except BaseException:
                        self._terminate_connection(conn)
                        raise

    @staticmethod
    def _terminate_connection(conn: Any) -> None:
        terminate = getattr(conn, "terminate", None)
        if callable(terminate):
            try:
                terminate()
            except Exception:  # noqa: BLE001 - preserve the source failure
                pass

    async def high_watermark(self) -> int:
        loop = asyncio.get_running_loop()
        timeout = self.timeout_seconds
        deadline = loop.time() + timeout
        conn: Any | None = None

        def remaining() -> float:
            return max(0.0, deadline - loop.time())

        try:
            connect_timeout = remaining()
            if connect_timeout <= 0:
                raise TimeoutError(f"lifecycle source high_watermark connect deadline exhausted ({timeout}s)")
            conn = await self._read_connection(connect_timeout)
            query_timeout = remaining()
            if query_timeout <= 0:
                raise TimeoutError(f"lifecycle source high_watermark query deadline exhausted ({timeout}s)")
            async with _source_writer_fence(conn, timeout=remaining(), table=self.table):
                if self.include_non_lifecycle:
                    val = await asyncio.wait_for(
                        conn.fetchval(
                            f"SELECT COALESCE(MAX(ingested_seq), 0) FROM {self.table}"
                        ),
                        timeout=remaining(),
                    )
                else:
                    val = await asyncio.wait_for(
                        conn.fetchval(
                            f"SELECT COALESCE(MAX(ingested_seq), 0) FROM {self.table} "
                            "WHERE event_type = ANY($1::text[])",
                            list(LIFECYCLE_EVENT_TYPE_QUERY),
                        ),
                        timeout=remaining(),
                    )
            return int(val or 0)
        finally:
            if (
                self._reuse_connections and conn is not None and self._reader is None
                and sys.exc_info()[0] is None and remaining() > 0
            ):
                self._reader = conn
                conn = None
            if conn is not None:
                close_timeout = remaining()
                if close_timeout <= 0:
                    self._terminate_connection(conn)
                    if sys.exc_info()[0] is None:
                        raise TimeoutError(f"lifecycle source high_watermark deadline exhausted before close ({timeout}s)")
                else:
                    try:
                        await asyncio.wait_for(conn.close(), timeout=close_timeout)
                    except BaseException:
                        self._terminate_connection(conn)
                        raise

    async def fetch_after(self, checkpoint: int, *, limit: int) -> list[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        timeout = self.timeout_seconds
        deadline = loop.time() + timeout
        conn: Any | None = None

        def remaining() -> float:
            return max(0.0, deadline - loop.time())

        try:
            connect_timeout = remaining()
            if connect_timeout <= 0:
                raise TimeoutError(f"lifecycle source fetch_after connect deadline exhausted ({timeout}s)")
            conn = await self._read_connection(connect_timeout)
            query_timeout = remaining()
            if query_timeout <= 0:
                raise TimeoutError(f"lifecycle source fetch_after query deadline exhausted ({timeout}s)")
            async with _source_writer_fence(conn, timeout=remaining(), table=self.table):
                if self.include_non_lifecycle:
                    rows = await asyncio.wait_for(
                        conn.fetch(
                            "SELECT ingested_seq, ingested_at, event_id, event_type, created_at, payload "
                            f"FROM {self.table} WHERE ingested_seq > $1 "
                            "ORDER BY ingested_seq ASC LIMIT $2",
                            int(checkpoint),
                            int(limit),
                        ),
                        timeout=remaining(),
                    )
                else:
                    rows = await asyncio.wait_for(
                        conn.fetch(
                            "SELECT ingested_seq, ingested_at, event_id, event_type, created_at, payload "
                            f"FROM {self.table} WHERE ingested_seq > $1 "
                            "AND event_type = ANY($2::text[]) "
                            "ORDER BY ingested_seq ASC LIMIT $3",
                            int(checkpoint),
                            list(LIFECYCLE_EVENT_TYPE_QUERY),
                            int(limit),
                        ),
                        timeout=remaining(),
                    )
                row_frontier = int(rows[-1]["ingested_seq"]) if rows else 0
                if not rows or (not self.include_non_lifecycle and len(rows) < int(limit)):
                    table_max = int(
                        await conn.fetchval(f"SELECT COALESCE(MAX(ingested_seq), 0) FROM {self.table}")
                        or 0
                    )
                    self.last_frontier_seq = max(row_frontier, table_max)
                else:
                    self.last_frontier_seq = row_frontier
        finally:
            if (
                self._reuse_connections and conn is not None and self._reader is None
                and sys.exc_info()[0] is None and remaining() > 0
            ):
                self._reader = conn
                conn = None
            if conn is not None:
                close_timeout = remaining()
                if close_timeout <= 0:
                    self._terminate_connection(conn)
                    if sys.exc_info()[0] is None:
                        raise TimeoutError(f"lifecycle source fetch_after deadline exhausted before close ({timeout}s)")
                else:
                    try:
                        await asyncio.wait_for(conn.close(), timeout=close_timeout)
                    except BaseException:
                        self._terminate_connection(conn)
                        raise
        result: list[dict[str, Any]] = []
        for row in rows:
            result.append(
                {
                    "ingested_seq": int(row["ingested_seq"]),
                    "ingested_at": row["ingested_at"].astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "event_id": row["event_id"],
                    "event_type": row["event_type"],
                    "created_at": row["created_at"].astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "payload": decode_event_payload(row["payload"]),
                }
            )
        return result

    async def start_listener(self) -> None:
        import asyncpg  # type: ignore[import]

        if self._listener is not None:
            return
        loop = asyncio.get_running_loop()
        timeout = self.timeout_seconds
        deadline = loop.time() + timeout
        conn: Any | None = None

        def remaining() -> float:
            return max(0.0, deadline - loop.time())

        try:
            connect_timeout = remaining()
            if connect_timeout <= 0:
                raise TimeoutError(f"lifecycle source start_listener connect deadline exhausted ({timeout}s)")
            conn = await asyncio.wait_for(asyncpg.connect(self.dsn), timeout=connect_timeout)
            listen_timeout = remaining()
            if listen_timeout <= 0:
                raise TimeoutError(f"lifecycle source start_listener deadline exhausted ({timeout}s)")

            def _notified(*_: Any) -> None:
                self._wake.set()

            await asyncio.wait_for(
                conn.add_listener(self.channel, _notified),
                timeout=listen_timeout,
            )
            self._listener = conn
            conn = None
        finally:
            if conn is not None:
                close_timeout = remaining()
                if close_timeout <= 0:
                    self._terminate_connection(conn)
                else:
                    try:
                        await asyncio.wait_for(conn.close(), timeout=close_timeout)
                    except BaseException:
                        self._terminate_connection(conn)
                        raise

    async def wait(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=max(0.05, timeout))
        except asyncio.TimeoutError:
            pass
        self._wake.clear()

    async def close(self) -> None:
        connections = (self._reader, self._listener)
        self._reader = self._listener = None
        for listener in connections:
            if listener is None:
                continue
            timeout = self.timeout_seconds
            try:
                await asyncio.wait_for(listener.close(), timeout=timeout)
            except BaseException:
                self._terminate_connection(listener)


def _record_worker_failure(projector: Any, error: BaseException) -> bool:
    if projector is None:
        print(
            "lifecycle projector startup failed; retaining worker for retry: "
            f"{type(error).__name__}: {error}",
            file=sys.stderr,
            flush=True,
        )
        return False
    error_message = f"{type(error).__name__}: {error}"
    try:
        projector.record_source_failure(error_message)
        return True
    except Exception as record_error:  # noqa: BLE001 - retry happens in-loop
        print(
            "lifecycle projector error publication failed; retaining worker for retry: "
            f"{type(record_error).__name__}: {record_error}",
            file=sys.stderr,
            flush=True,
        )
        return False


def _relational_writer_backend() -> str:
    return os.getenv(RELATIONAL_WRITER_BACKEND_ENV, "shadow").strip().lower()


def _configured_relational_projector() -> RelationalLifecycleProjector:
    backend = _relational_writer_backend()
    if backend in {"disabled", "legacy_json", "json"}:
        raise RuntimeError(
            f"Legacy JSON projector writer is retired; {RELATIONAL_WRITER_BACKEND_ENV} "
            f"must be 'shadow', 'postgres', or 'relational' (got {backend!r})"
        )
    if backend not in {RELATIONAL_WRITER_BACKEND_SHADOW, "postgres", "relational"}:
        raise RuntimeError(
            f"{RELATIONAL_WRITER_BACKEND_ENV} must be 'shadow', 'postgres', or 'relational'"
        )
    dsn = os.getenv(RELATIONAL_WRITER_DSN_ENV, "").strip() or os.getenv("TELEMETRY_DB_DSN", "").strip()
    if not dsn:
        raise RuntimeError(
            f"{RELATIONAL_WRITER_DSN_ENV} or TELEMETRY_DB_DSN is required for relational writing"
        )
    source_timeout_raw = (
        os.getenv("LIFECYCLE_PROJECTOR_PROJECTION_TIMEOUT_SECONDS")
        or os.getenv("LIFECYCLE_PROJECTOR_DB_TIMEOUT_SECONDS")
        or os.getenv("LIFECYCLE_PROJECTOR_SOURCE_TIMEOUT_SECONDS")
        or ""
    )
    projection_timeout = _validate_source_timeout(
        source_timeout_raw,
        name="LIFECYCLE_PROJECTOR_PROJECTION_TIMEOUT_SECONDS",
        default=DEFAULT_PROJECTION_TIMEOUT_SECONDS,
    )
    connect_timeout_raw = os.getenv("LIFECYCLE_PROJECTOR_PROJECTION_CONNECT_TIMEOUT_SECONDS", "")
    connect_timeout = (
        _validate_source_timeout(
            connect_timeout_raw,
            name="LIFECYCLE_PROJECTOR_PROJECTION_CONNECT_TIMEOUT_SECONDS",
            default=projection_timeout,
        )
        if connect_timeout_raw.strip()
        else projection_timeout
    )
    statement_timeout_raw = os.getenv("LIFECYCLE_PROJECTOR_PROJECTION_STATEMENT_TIMEOUT_SECONDS", "")
    statement_timeout = (
        _validate_source_timeout(
            statement_timeout_raw,
            name="LIFECYCLE_PROJECTOR_PROJECTION_STATEMENT_TIMEOUT_SECONDS",
            default=projection_timeout,
        )
        if statement_timeout_raw.strip()
        else projection_timeout
    )
    lock_timeout_raw = os.getenv("LIFECYCLE_PROJECTOR_PROJECTION_LOCK_TIMEOUT_SECONDS", "")
    lock_timeout = (
        _validate_source_timeout(
            lock_timeout_raw,
            name="LIFECYCLE_PROJECTOR_PROJECTION_LOCK_TIMEOUT_SECONDS",
            default=projection_timeout,
        )
        if lock_timeout_raw.strip()
        else projection_timeout
    )
    store = ProjectionStore(
        dsn,
        schema=os.getenv(RELATIONAL_WRITER_SCHEMA_ENV, RELATIONAL_WRITER_DEFAULT_SCHEMA),
        bootstrap=False,
        timeout_seconds=projection_timeout,
        connect_timeout_seconds=connect_timeout,
        statement_timeout_seconds=statement_timeout,
        lock_timeout_seconds=lock_timeout,
        reuse_connections=True,
    )
    return RelationalLifecycleProjector(
        store,
        deployment_sha=os.getenv("GIT_SHA", "unknown"),
    )


SWEEP_ENABLED_ENV = "LIFECYCLE_PROJECTOR_RECLASSIFY_ENABLED"
SWEEP_INTERVAL_ENV = "LIFECYCLE_PROJECTOR_RECLASSIFY_INTERVAL_SECONDS"
SWEEP_BATCH_ENV = "LIFECYCLE_PROJECTOR_RECLASSIFY_BATCH_SIZE"
DEFAULT_SWEEP_INTERVAL_SECONDS = 10.0
DEFAULT_SWEEP_BATCH_SIZE = 1000


class StaleOpenSweeper:
    """Applies at most one bounded stale-open reclassification batch per interval.

    Runs only after the projector has been ready (source verified), in its own
    short transaction on a worker thread, and never raises: a failure is logged
    and retried at the next interval.
    """

    def __init__(
        self,
        run_batch: Callable[[datetime, int, int], Mapping[str, int]],
        *,
        interval_seconds: float = DEFAULT_SWEEP_INTERVAL_SECONDS,
        batch_size: int = DEFAULT_SWEEP_BATCH_SIZE,
        deadline_seconds: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.run_batch = run_batch
        self.interval_seconds = max(0.1, float(interval_seconds))
        self.batch_size = max(1, int(batch_size))
        self.deadline_seconds = deadline_seconds
        self._clock = clock
        self._next_due = 0.0
        self.last_result: Mapping[str, int] = {}

    async def maybe_sweep(self) -> bool:
        now = self._clock()
        if now < self._next_due:
            return False
        self._next_due = now + self.interval_seconds
        from services.trade_journey.materializer import RECONCILIATION_DEADLINE_SECONDS  # noqa: PLC0415

        deadline = self.deadline_seconds if self.deadline_seconds is not None else RECONCILIATION_DEADLINE_SECONDS
        try:
            result = await asyncio.to_thread(
                self.run_batch, datetime.now(timezone.utc), int(deadline), self.batch_size
            )
        except Exception:  # noqa: BLE001 - sweep must never fail the tick
            logger.exception("stale-open reclassification sweep failed; retrying next interval")
            return False
        self.last_result = dict(result)
        if result:
            logger.info("stale-open reclassification batch: %s", dict(result))
        return True


def _configured_sweeper(projector: "RelationalLifecycleProjector") -> StaleOpenSweeper | None:
    if os.getenv(SWEEP_ENABLED_ENV, "1").strip().lower() in {"0", "false", "no", "off"}:
        return None
    from services.trade_journey.projection_migration import sql_reclassify_batch_runner  # noqa: PLC0415

    interval = _validate_source_timeout(
        os.getenv(SWEEP_INTERVAL_ENV, ""), name=SWEEP_INTERVAL_ENV, default=DEFAULT_SWEEP_INTERVAL_SECONDS
    )
    batch = max(1, int(os.getenv(SWEEP_BATCH_ENV, "") or DEFAULT_SWEEP_BATCH_SIZE))
    return StaleOpenSweeper(
        sql_reclassify_batch_runner(projector.store._connect_db),
        interval_seconds=interval,
        batch_size=batch,
    )


def _configured_receipt_pruner(
    projector: "RelationalLifecycleProjector",
) -> NonLifecycleReceiptPruneJob | None:
    if os.getenv(RECEIPT_PRUNE_ENABLED_ENV, "1").strip().lower() in {"0", "false", "no", "off"}:
        return None
    store = getattr(projector, "store", None)
    if store is None or not hasattr(store, "prune_non_lifecycle_receipts"):
        return None
    interval = _validate_source_timeout(
        os.getenv(RECEIPT_PRUNE_INTERVAL_SECONDS_ENV, ""),
        name=RECEIPT_PRUNE_INTERVAL_SECONDS_ENV,
        default=DEFAULT_RECEIPT_PRUNE_INTERVAL_SECONDS,
    )
    batch_size = max(
        1,
        int(os.getenv(RECEIPT_PRUNE_BATCH_SIZE_ENV, "") or DEFAULT_RECEIPT_PRUNE_BATCH_SIZE),
    )
    max_batches = max(
        1,
        int(
            os.getenv(RECEIPT_PRUNE_MAX_BATCHES_ENV, "")
            or DEFAULT_RECEIPT_PRUNE_MAX_BATCHES_PER_RUN
        ),
    )
    statement_timeout_ms = max(
        100,
        int(
            os.getenv(RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS_ENV, "")
            or DEFAULT_RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS
        ),
    )
    return NonLifecycleReceiptPruneJob(
        store,
        interval_seconds=interval,
        batch_size=batch_size,
        max_batches_per_run=max_batches,
        statement_timeout_ms=statement_timeout_ms,
    )


def _controller_ready(controller: Mapping[str, Any]) -> bool:
    return (
        controller.get("status") == "ready"
        and bool(controller.get("accepted_live"))
        and controller.get("mode") == "live"
        and int(controller.get("backlog", 0)) == 0
        and int(controller.get("quarantine_count", controller.get("unresolved_quarantine_count", 0))) == 0
    )


class ContainerHealthFile:
    """Process-local heartbeat, separate from durable projection truth.

    One tiny file, atomically replaced with a same-directory temporary file.
    Throttling uses monotonic time; the shell reader compares the wall epoch.
    """

    def __init__(
        self,
        path: Path | None = None,
        *,
        monotonic_clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = path if path is not None else Path(
            os.getenv("LIFECYCLE_PROJECTOR_HEALTH_FILE", str(CONTAINER_HEALTH_FILE))
        )
        self.temporary = self.path.with_name(self.path.name + ".tmp")
        self.monotonic_clock = monotonic_clock
        self.wall_clock = wall_clock
        self.last_write: float | None = None

    def reset(self) -> None:
        # A process restart must not inherit the previous process's ready bit.
        self.path.unlink(missing_ok=True)
        self.temporary.unlink(missing_ok=True)

    def maybe_write(self, controller: Mapping[str, Any]) -> bool:
        now = self.monotonic_clock()
        if self.last_write is not None and now - self.last_write < CONTAINER_HEALTH_WRITE_SECONDS:
            return False
        try:
            self.temporary.write_text(
                f"{int(self.wall_clock())} {int(_controller_ready(controller))}\n",
                encoding="ascii",
            )
            self.temporary.replace(self.path)
        finally:
            self.temporary.unlink(missing_ok=True)
        self.last_write = now
        return True


async def run_worker(*, include_non_lifecycle: bool | None = None) -> int:
    dsn = os.getenv("TELEMETRY_DB_DSN", "").strip()
    if not dsn:
        raise RuntimeError("TELEMETRY_DB_DSN is required")
    source_timeout_raw = (
        os.getenv("LIFECYCLE_PROJECTOR_SOURCE_TIMEOUT_SECONDS")
        or os.getenv("LIFECYCLE_PROJECTOR_DB_TIMEOUT_SECONDS")
        or ""
    )
    source_timeout = _validate_source_timeout(
        source_timeout_raw,
        name="LIFECYCLE_PROJECTOR_SOURCE_TIMEOUT_SECONDS",
        default=DEFAULT_SOURCE_TIMEOUT_SECONDS,
    )
    startup_timeout_raw = os.getenv("LIFECYCLE_PROJECTOR_STARTUP_TIMEOUT_SECONDS", "")
    startup_timeout = _validate_source_timeout(
        startup_timeout_raw,
        name="LIFECYCLE_PROJECTOR_STARTUP_TIMEOUT_SECONDS",
        default=DEFAULT_SOURCE_STARTUP_TIMEOUT_SECONDS,
    )
    effective_include_non_lifecycle = (
        bool(include_non_lifecycle)
        if include_non_lifecycle is not None
        else (
            os.getenv("LIFECYCLE_PROJECTOR_INCLUDE_NON_LIFECYCLE", "0").strip().lower()
            in {"1", "true", "yes", "on"}
        )
    )
    source = PostgresLifecycleSource(
        dsn,
        include_non_lifecycle=effective_include_non_lifecycle,
        timeout_seconds=source_timeout,
        startup_timeout_seconds=startup_timeout,
        reuse_connections=True,
    )
    interval = min(30.0, max(0.1, float(os.getenv("LIFECYCLE_PROJECTOR_POLL_SECONDS", "1"))))
    batch_size = max(1, int(os.getenv("LIFECYCLE_PROJECTOR_BATCH_SIZE", "500")))
    max_ticks = max(0, int(os.getenv("LIFECYCLE_PROJECTOR_MAX_TICKS", "0")))
    tick = 0
    recovery_target = 0
    source_ready = False
    projector: RelationalLifecycleProjector | None = None
    sweeper: StaleOpenSweeper | None = None
    receipt_pruner: NonLifecycleReceiptPruneJob | None = None
    sweep_configured = False
    health_file = ContainerHealthFile()
    health_file.reset()
    try:
        while True:
            tick += 1
            poll_succeeded = False
            try:
                if projector is None:
                    projector = _configured_relational_projector()
                    if effective_include_non_lifecycle and hasattr(
                        projector, "persist_non_lifecycle_receipts"
                    ):
                        projector.persist_non_lifecycle_receipts = True
                if not source_ready:
                    await source.verify_read_contract()
                    recovery_target = await source.high_watermark()
                    await source.start_listener()
                    source_ready = True
                high = await source.high_watermark()
                rows = await source.fetch_after(projector.checkpoint, limit=batch_size)
                # fetch_after holds the canonical writer fence while establishing
                # this frontier; use its own snapshot's bound, not an earlier poll.
                frontier = int(
                    getattr(source, "last_frontier_seq", 0)
                    or (max((int(row.get("ingested_seq", 0)) for row in rows), default=high)
                        if not hasattr(source, "last_frontier_seq") else 0)
                )
                high = max(high, frontier)
                mode = "recovery" if projector.checkpoint < recovery_target else "live"
                if rows:
                    projector.project_records(
                        rows,
                        mode=mode,
                        source_high_watermark=high,
                        source_frontier_seq=frontier,
                    )
                else:
                    projector.record_poll(
                        source_high_watermark=high,
                        backlog=max(0, high - max(projector.checkpoint, frontier)),
                        mode=mode,
                        source_frontier_seq=frontier,
                    )
                if projector.checkpoint >= recovery_target:
                    recovery_target = projector.checkpoint
                if not sweep_configured and source_ready:
                    sweep_configured = True
                    try:
                        sweeper = _configured_sweeper(projector)
                    except Exception:  # noqa: BLE001
                        logger.exception("stale-open sweep configuration invalid; sweep disabled")
                        sweeper = None
                    try:
                        receipt_pruner = _configured_receipt_pruner(projector)
                    except Exception:  # noqa: BLE001
                        logger.exception("receipt prune configuration invalid; prune disabled")
                        receipt_pruner = None
                if sweeper is not None:
                    await sweeper.maybe_sweep()
                if receipt_pruner is not None:
                    await receipt_pruner.maybe_prune()
                poll_succeeded = True
            except (RuntimeError, ValueError):
                raise
            except Exception as exc:  # noqa: BLE001 - durable controller records failure
                _record_worker_failure(projector, exc)
                if not source_ready:
                    await source.close()
            # Read the in-process controller snapshot, without another DB read.
            # Failed polls publish not-ready even if the failure DB write failed.
            health_file.maybe_write(projector.controller if poll_succeeded else {})
            if max_ticks and tick >= max_ticks:
                return 0
            await source.wait(interval)
    finally:
        await source.close()
        if receipt_pruner is not None:
            await receipt_pruner.stop()
        if projector is not None and hasattr(getattr(projector, "store", None), "close"):
            projector.store.close()


def healthcheck() -> int:
    relational_projector = _configured_relational_projector()
    controller = relational_projector.controller
    ready = _controller_ready(controller)
    payload = {
        "schema_version": "pantheon.lifecycle-projector-relational-health.v1",
        "writer_backend": RELATIONAL_WRITER_BACKEND_SHADOW,
        "ready": ready,
        "controller": controller,
    }
    if not ready:
        print(f"lifecycle relational projector unhealthy: {_canonical_json(payload)}")
        return 1
    print(_canonical_json(payload))
    return 0


def _backfill(input_path: Path, *, mode: str) -> int:
    raw = json.loads(input_path.read_text(encoding="utf-8"))
    records = raw.get("records") if isinstance(raw, Mapping) else raw
    if not isinstance(records, list):
        raise ValueError("backfill input must be a list or {'records': [...]} object")
    frontier = int(raw.get("source_frontier_seq") or 0) if isinstance(raw, Mapping) else 0
    projector = _configured_relational_projector()
    result = projector.project_records(
        records,
        mode=mode,
        source_frontier_seq=frontier,
    )
    print(_canonical_json(result.__dict__))
    return 0


def _prune_receipts(
    *,
    batch_size: int = DEFAULT_RECEIPT_PRUNE_BATCH_SIZE,
    max_batches: int | None = DEFAULT_RECEIPT_PRUNE_MAX_BATCHES_PER_RUN,
    statement_timeout_ms: int = DEFAULT_RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS,
) -> int:
    projector = _configured_relational_projector()
    result = projector.store.prune_non_lifecycle_receipts(
        batch_size=batch_size,
        max_batches=max_batches,
        statement_timeout_ms=statement_timeout_ms,
    )
    print(_canonical_json(result.to_dict()))
    return 0 if result.status == "ok" else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("run")
    subparsers.add_parser("healthcheck")
    prune_parser = subparsers.add_parser("prune-receipts")
    prune_parser.add_argument(
        "--batch-size", type=int, default=DEFAULT_RECEIPT_PRUNE_BATCH_SIZE
    )
    prune_parser.add_argument(
        "--max-batches", type=int, default=DEFAULT_RECEIPT_PRUNE_MAX_BATCHES_PER_RUN
    )
    prune_parser.add_argument(
        "--statement-timeout-ms",
        type=int,
        default=DEFAULT_RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS,
    )
    for command in ("backfill", "replay"):
        child = subparsers.add_parser(command)
        child.add_argument("--input", type=Path, required=True)
    repair_parser = subparsers.add_parser("repair-causes")
    from services.trade_journey.cause_repair import (
        configure_cli_parser as _configure_repair_cli_parser,
        run_from_cli_args as _run_repair_from_cli_args,
    )

    _configure_repair_cli_parser(repair_parser)
    args = parser.parse_args(argv)
    if args.command == "run":
        return asyncio.run(run_worker())
    if args.command == "healthcheck":
        return healthcheck()
    if args.command == "prune-receipts":
        return _prune_receipts(
            batch_size=args.batch_size,
            max_batches=args.max_batches,
            statement_timeout_ms=args.statement_timeout_ms,
        )
    if args.command == "repair-causes":
        return _run_repair_from_cli_args(args)
    return _backfill(args.input, mode=args.command)


if __name__ == "__main__":
    raise SystemExit(main())
