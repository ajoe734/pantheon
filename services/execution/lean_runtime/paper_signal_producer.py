"""Paper signal producer.

Fills the gap where active paper ``RuntimeBinding``s have a healthy execution
runtime (the paper ``SignalConsumer`` drain loop) but **no upstream signal
source**, so the loop never closes.

Discovers eligible paper bindings from the runtime-manager and uses a
first-class ``DecisionSignalProducer`` to validate and enqueue identity-complete
signals onto their binding-scoped Redis queues.

Fail-closed by construction: this only ever enqueues *paper* signals that the
runtime matches with simulated fills (``submitted_to_broker=false``). It never
enables live broker connect or order placement; those remain gated by the
runtime activation guard.
"""
from __future__ import annotations

import copy
import hashlib
import json
import time
import logging
import math
import os
import sys
import signal
from contextlib import contextmanager
import uuid
from types import SimpleNamespace
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Sequence

from services.execution.artifact_loader import (
    ArtifactLoadError,
    ArtifactLoader,
    ExecutionMode,
)
from services.execution.ibkr_adapter import normalize_us_symbol
from services.execution.lean_runtime.expression_inputs import (
    ExpressionInputsUnavailable,
    build_production_expression_inputs,
)
from services.execution.lean_runtime.symbol_parser import (
    SymbolParseError,
    _CRYPTO_QUOTES,
    _TAIWAN_VENUE_SUFFIXES,
    is_executable_symbol,
    is_taiwan_venue_symbol,
    validate_executable_symbol,
)
from services.execution.lean_runtime.intraday_settlement import (
    ENQUEUED_RECORD_SUFFIX,

    SETTLEMENT_RECORD_SUFFIX,
    STATUS_SETTLED,
    STATUS_EXPIRED,
    PENDING_RECORD_SUFFIX,
    advance_decision,
    supersede_pending_decision,
    operator_pause_covers_target,
    PENDING_DISCOVERY_DAYS,
    index_slot_id,
    parse_ts,
    ExecutionPlan,
    IntradayWindowError,
    STATUS_PENDING,
    is_intraday_frequency,
    pending_record,
    plan_daily_next_open_decision,
    plan_next_session_decision,
    DAILY_FREQUENCY,
)
from services.registry.strategy_artifact import BAR_FREQUENCY_DATASETS
from services.execution.lean_runtime.instrument_candidates import TAIPEI_TZ
from services.execution.market_snapshot_admission import (
    SnapshotAdmissionDecision,
    admit_market_snapshot,
)
from services.execution.shioaji_adapter import normalize_taiwan_symbol

from services.worker_health import healthcheck as check_worker_health
from services.worker_health import write_health
from services.runtime_auth import RuntimeManagerAuthConfig, resolve_runtime_manager_auth
from services.trade_journey.correlation_envelope import (
    CorrelationEnvelopeError,
    mint_trade_envelope,
    propagate_envelope,
    validate_envelope,
)

log = logging.getLogger(__name__)

SIGNAL_SCHEMA_VERSION = "1.0"
_WORKER_NAME = "paper-signal-producer"
DECISION_JOURNEY_SUFFIX = "#journey"
DECISION_SENT_SUFFIX = "#lifecycle-sent:"


def _decision_telemetry(binding: Mapping[str, Any]) -> Any:
    """Use the runtime's schema and transport with the discovered binding snapshot."""
    from services.execution.lean_runtime.paper_runtime import RuntimeTelemetryEmitter
    from services.execution.lean_runtime.runtime_identity import RuntimeIdentity

    return RuntimeTelemetryEmitter(
        RuntimeIdentity.from_env({
            "PANTHEON_RUNTIME_ROLE": _WORKER_NAME,
            "PANTHEON_TELEMETRY_URL": os.getenv("PANTHEON_TELEMETRY_URL") or os.getenv("PANTHEON_TELEMETRY_API_URL", ""),
        }),
        SimpleNamespace(resolve=lambda: dict(binding)),
    )


@dataclass(frozen=True)
class BindingRef:
    """The minimal binding context a producer needs to emit a signal."""

    binding_id: str
    strategy_id: str
    symbol: str = "AAPL.US"
    tenant_id: str = "default"
    environment: str = "paper"
    market: str | None = None
    venue: str | None = None
    market_code: str | None = None
    exchange: str | None = None
    country: str | None = None
    metadata: Mapping[str, Any] | None = None
    runtime_id: str | None = None


# A strategy turns a binding + wall-clock into zero or more signal payloads.
Strategy = Callable[[BindingRef, str], list[dict[str, Any]]]


def build_smoke_signal(
    binding: BindingRef,
    now_iso: str,
    *,
    action: str = "BUY",
    direction: str = "LONG",
    quantity: float = 7,
    quantity_type: str = "SHARES",
    seq: int = 0,
) -> dict[str, Any]:
    """Build one schema-valid signal payload for *binding*.

    The shape satisfies both ``validate_signal_payload_minimal`` (store side)
    and the canonical ``services/research/schema.json`` consumer validation.
    """
    signal_id = f"sig-{binding.binding_id}-{now_iso}-{seq}"
    run_id = f"run-{binding.binding_id}-{now_iso}-{seq}"
    envelope = mint_trade_envelope(
        {
            "tenant_id": binding.tenant_id,
            "environment": binding.environment,
        },
        producer="execution.paper-signal-producer",
        event_id=f"signal:{signal_id}",
        now=now_iso,
    )
    signal = {
        "version": SIGNAL_SCHEMA_VERSION,
        "signal_id": signal_id,
        "strategy_id": binding.strategy_id,
        "timestamp": now_iso,
        "symbol": binding.symbol,
        "action": action,
        "direction": direction,
        "quantity": quantity,
        "quantity_type": quantity_type,
        "binding_id": binding.binding_id,
        "run_id": run_id,
        "tenant_id": binding.tenant_id,
        "environment": binding.environment,
        "journey_id": envelope["journey_id"],
        "correlation_envelope": envelope,
        "metadata": {
            "tenant_id": binding.tenant_id,
            "environment": binding.environment,
            "journey_id": envelope["journey_id"],
            "is_real_order": False,
            "is_real_capital": False,
        },
    }
    if binding.runtime_id:
        signal["runtime_id"] = binding.runtime_id
    return signal


class SmokeStrategy:
    """Minimal deterministic strategy: one BUY signal per tick.

    Useful for proving a paper binding closes the loop and for soak/smoke runs.
    Not an alpha source — real strategies replace this callable.
    """

    def __init__(self, *, quantity: float = 7) -> None:
        self._quantity = quantity
        self._seq = 0

    def __call__(self, binding: BindingRef, now_iso: str) -> list[dict[str, Any]]:
        self._seq += 1
        return [build_smoke_signal(binding, now_iso, quantity=self._quantity, seq=self._seq)]


class BoundedPaperStrategy:
    """Explicit smoke/profile-only bounded paper strategy.

    Generates identity-complete decision dictionary carrying tenant, persona,
    binding, runtime, and pool identities, asserting simulated order constraints.
    The deployable runner never selects this strategy unless the operator sets
    ``PAPER_SIGNAL_STRATEGY=smoke``.
    """

    def __init__(self, *, quantity: float = 7, symbol: str = "AAPL.US") -> None:
        self._quantity = quantity
        self._symbol = symbol
        self._seq = 0

    def __call__(self, binding: dict[str, Any] | BindingRef, now_iso: str) -> dict[str, Any]:
        self._seq += 1
        b_dict = _binding_dict_from_obj(binding)
        binding_id = b_dict["binding_id"]
        runtime_id = b_dict["runtime_id"]
        capital_pool_id = b_dict["capital_pool_id"]
        artifact_id = b_dict["artifact_id"]
        artifact_version = b_dict["artifact_version"]
        pcb_id = b_dict.get("persona_capital_binding_id")

        # Extract persona_id from pcb_id (e.g. pcb-smoke-001 -> smoke)
        persona_id = "default-persona"
        if pcb_id and pcb_id.startswith("pcb-"):
            parts = pcb_id.split("-")
            if len(parts) >= 2:
                persona_id = parts[1]

        binding_metadata = b_dict.get("metadata") if isinstance(b_dict.get("metadata"), Mapping) else {}
        tenant_id = (
            b_dict.get("tenant_id")
            or binding_metadata.get("tenant_id")
            or os.getenv("PANTHEON_TENANT_ID", "default")
        )
        environment = str(
            b_dict.get("environment")
            or b_dict.get("deployment_stage")
            or b_dict.get("deployment_mode")
            or binding_metadata.get("environment")
            or "paper"
        ).strip().lower()
        strategy_id = (
            binding_metadata.get("strategy_id")
            or b_dict.get("strategy_id")
            or "smoke-strategy"
        )
        symbol = b_dict.get("symbol") or self._symbol

        decision = {
            "decision_id": f"dec-{binding_id}-{now_iso}-{self._seq}",
            "strategy_id": strategy_id,
            "timestamp": now_iso,
            "symbol": symbol,
            "action": "BUY",
            "direction": "LONG",
            "quantity": self._quantity,
            "quantity_type": "SHARES",
            "binding_id": binding_id,
            "runtime_id": runtime_id,
            "capital_pool_id": capital_pool_id,
            "run_id": f"run-{binding_id}-{now_iso}-{self._seq}",
            "tenant_id": tenant_id,
            "environment": environment,
            "source_worker": "paper-signal-producer",
            "metadata": {
                "tenant_id": tenant_id,
                "environment": environment,
                "persona_id": persona_id,
                "persona_capital_binding_id": pcb_id,
                "capital_pool_id": capital_pool_id,
                "artifact_id": artifact_id,
                "artifact_version": artifact_version,
                "is_real_order": False,
                "is_real_capital": False,
            }
        }

        # Check if binding carries a pinned strategy_artifact or Object Store reference
        strategy_artifact = binding_metadata.get("strategy_artifact") or b_dict.get("strategy_artifact")
        object_store = binding_metadata.get("object_store") or b_dict.get("object_store")

        if not strategy_artifact and object_store and artifact_id and artifact_version:
            try:
                from services.execution.artifact_loader import ArtifactLoader, ExecutionMode
                loader = ArtifactLoader.from_runtime(object_store)
                loaded = loader.load(
                    strategy_id=artifact_id,
                    version=artifact_version,
                    execution_mode=ExecutionMode.PAPER,
                )
                if loaded and loaded.metadata:
                    strategy_artifact = loaded.metadata.get("strategy_artifact") or loaded.metadata
            except Exception as exc:
                log.warning("ArtifactLoader failed to load artifact for binding %s: %s", binding_id, exc)

        if strategy_artifact and isinstance(strategy_artifact, Mapping):
            try:
                from services.registry.strategy_artifact import evaluate_strategy_action
                closes = binding_metadata.get("recent_closes") or b_dict.get("recent_closes")
                features = binding_metadata.get("features") or b_dict.get("features")
                if closes and isinstance(closes, Sequence) and len(closes) >= 2:
                    action = evaluate_strategy_action(
                        strategy_artifact,
                        closes,
                        features=features if isinstance(features, Mapping) else None,
                        decision_time=now_iso,
                    )
                    decision["action"] = action
                    if action == "SELL":
                        decision["direction"] = "SHORT"
            except Exception as exc:
                log.warning("Failed to evaluate strategy_artifact for binding %s: %s", binding_id, exc)

        return decision


EXPRESSION_LAYER_ENV = "PANTHEON_PAPER_EXPRESSION_LAYER"
SSF_NORMALIZED_ROOT_ENV = "PANTHEON_TAIFEX_SSF_NORMALIZED_ROOT"


def expression_layer_enabled() -> bool:
    """Global switch for layer C; anything but an explicit on-value is off."""
    return os.getenv(EXPRESSION_LAYER_ENV, "off").strip().lower() in {"on", "1", "true", "yes"}


def apply_expression_record(
    decision: dict[str, Any],
    view: Mapping[str, Any],
    stored: Mapping[str, Any],
) -> dict[str, Any]:
    """Carry a persisted Chosen/NoTrade record in the decision envelope.

    ``stored`` is ``{"record", "kind", "multiplier"}`` as persisted before any
    order.  The view fields always ride on the decision metadata.  A Chosen
    record rewrites action/direction/quantity to the chosen instrument and
    units; a NoTrade becomes a HOLD so the runtime publishes it as a noop and
    consumes the bar.
    """
    from services.execution.lean_runtime.expression_policy import is_no_trade
    from services.execution.lean_runtime.futures_session_inputs import (
        attach_futures_session_inputs,
    )
    from services.execution.lean_runtime.instrument_candidates import (
        parse_instrument_id,
    )

    record = dict(stored["record"])
    metadata = decision.setdefault("metadata", {})
    metadata["strength"] = view.get("strength")
    metadata["momentum"] = view.get("momentum")
    metadata["view_direction"] = view.get("direction")
    metadata["decision_id"] = record.get("decision_id") or decision.get("decision_id")
    metadata["expression_decision"] = record
    decision_day = str(decision.get("timestamp") or "")[:10]
    if decision_day:
        metadata.setdefault("trade_date", decision_day)
        metadata.setdefault("as_of_trading_day", decision_day)
    candidates_list: list[dict[str, Any]] = []
    book_before: Mapping[str, Any] | None = None
    replay_input = stored.get("replay_input")
    if isinstance(replay_input, Mapping):
        metadata["expression_replay_input"] = dict(replay_input)
        raw_cands = replay_input.get("candidates")
        if isinstance(raw_cands, Sequence) and not isinstance(raw_cands, (str, bytes)):
            candidates_list = [dict(c) for c in raw_cands if isinstance(c, Mapping)]
        if isinstance(replay_input.get("book_before"), Mapping):
            book_before = replay_input["book_before"]
    pre_trade_sizing = stored.get("pre_trade_sizing")
    if isinstance(pre_trade_sizing, Mapping):
        from services.execution.lean_runtime.expression_policy import compact_pre_trade_sizing

        metadata["pre_trade_sizing"] = compact_pre_trade_sizing(pre_trade_sizing)
        for pol_key in ("risk_policy_id", "risk_policy_version", "risk_policy_digest"):
            if pre_trade_sizing.get(pol_key) is not None:
                metadata.setdefault(pol_key, pre_trade_sizing.get(pol_key))
    if isinstance(replay_input, Mapping) and isinstance(replay_input.get("budget"), Mapping):
        replay_budget = replay_input["budget"]
        for pol_key in ("risk_policy_id", "risk_policy_version", "risk_policy_digest"):
            if replay_budget.get(pol_key) is not None:
                metadata.setdefault(pol_key, replay_budget.get(pol_key))
    metadata["reason_code"] = record.get("reason_code")
    attach_futures_session_inputs(
        decision,
        book_before,
        trade_date=metadata.get("trade_date") or decision_day,
    )
    if is_no_trade(record):
        decision["action"] = "HOLD"
        return decision
    side = str(record["side"])
    closing = record.get("reason_code") == "close_leg"
    decision["action"] = "BUY" if side == "buy" else "SELL"
    # A closing leg takes the direction of the position it closes.
    decision["direction"] = "LONG" if (side == "buy") != closing else "SHORT"
    decision["quantity"] = int(record["units"])
    decision["quantity_type"] = "SHARES"
    inst_id = str(record["instrument_id"])
    metadata["instrument_id"] = inst_id
    chosen_candidate = next(
        (c for c in candidates_list if c.get("instrument_id") == inst_id),
        {},
    )
    effective_kind = stored.get("kind") or chosen_candidate.get("kind")
    if effective_kind is None and inst_id.startswith("ssf:"):
        effective_kind = "stock_future"
    metadata["kind"] = effective_kind
    metadata["units"] = int(record["units"])
    metadata["multiplier"] = (
        stored.get("multiplier")
        or chosen_candidate.get("multiplier")
        or 1
    )
    if candidates_list:
        admitted = list(candidates_list)
        if closing and not any(c.get("instrument_id") == inst_id for c in admitted):
            admitted.append(
                {
                    "instrument_id": inst_id,
                    "kind": effective_kind,
                    "multiplier": metadata["multiplier"],
                }
            )
        metadata["candidates"] = admitted
    if effective_kind == "stock_future" or inst_id.startswith("ssf:"):
        parsed_inst: dict[str, Any] = {}
        if inst_id.startswith("ssf:"):
            try:
                parsed_inst = parse_instrument_id(inst_id)
            except ValueError:
                parsed_inst = {}
        contract_val = chosen_candidate.get("contract") or parsed_inst.get("contract")
        month_val = chosen_candidate.get("contract_month") or parsed_inst.get("contract_month")
        if contract_val is not None:
            metadata["contract"] = contract_val
        if month_val is not None:
            metadata["contract_month"] = month_val
        if chosen_candidate.get("price") is not None:
            metadata["futures_settlement_price"] = chosen_candidate["price"]
        for cand_key in (
            "price_basis",
            "price_date",
            "initial_margin_per_unit",
            "maintenance_margin_per_unit",
            "fee_per_unit_per_side",
            "tax_rate_per_side",
            "expiry",
            "last_trading_day",
        ):
            if chosen_candidate.get(cand_key) is not None:
                metadata[cand_key] = chosen_candidate[cand_key]
    return decision


class SignalDecisionUnavailable(RuntimeError):
    """A binding cannot produce a governed paper decision on this tick."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = str(code)
        self.detail = str(detail)
        super().__init__(f"{self.code}: {self.detail}")


class CurrentArtifactStrategy:
    """Evaluate the exact approved artifact pinned by the current binding.

    This is the normal paper runner strategy.  It has no BUY/SELL fallback: an
    unavailable artifact, identity mismatch, invalid checksum, or absent market
    snapshot yields a degraded binding tick and zero queued signals.
    """

    _SUPPORTED_INTERPRETER = (
        "services.registry.strategy_artifact:evaluate_strategy_action"
    )
    _SUPPORTED_INTERPRETERS: frozenset[str] = frozenset(
        {
            "services.registry.strategy_artifact:evaluate_strategy_action",
            "services.registry.strategy_artifact:evaluate_strategy_view",
            "services.registry.factor_rule:evaluate_factor_rule_action",
            "services.registry.factor_rule:evaluate_factor_rule_view",
        }
    )
    _SUPPORTED_STRATEGY_KINDS: frozenset[str] = frozenset(
        {
            "close_to_close_momentum",
            "factor_rule_v1",
            "persona_portfolio_v1",
        }
    )

    def __init__(
        self,
        *,
        expression_layer: bool | None = None,
        candidates_builder: Callable[..., list[dict[str, Any]]] | None = None,
        decider: Callable[..., Any] | None = None,
        expression_inputs: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    ) -> None:
        self._expression_layer = expression_layer
        self._candidates_builder = candidates_builder
        self._decider = decider
        self._expression_inputs = expression_inputs

    def _expression_on(self) -> bool:
        if self._expression_layer is not None:
            return bool(self._expression_layer)
        return expression_layer_enabled()

    def _expression_step(
        self,
        *,
        view: dict[str, Any],
        decision_id: str,
        symbol: str,
        closes: Sequence[float],
        market_input: Mapping[str, Any],
        strategy_artifact: Mapping[str, Any],
        b_dict: Mapping[str, Any],
        metadata: Mapping[str, Any],
        now_iso: str,
        allocation: Mapping[str, Any] | None = None,
        frozen_inputs: Mapping[str, Any] | None = None,
        reconcile_instrument_id: str | None = None,
    ) -> dict[str, Any]:
        from services.execution.lean_runtime import expression_policy
        from services.execution.lean_runtime.instrument_candidates import (
            build_candidates,
            normalize_underlying_code,
        )

        underlying = normalize_underlying_code(symbol)
        unavailable: ExpressionInputsUnavailable | None = None
        if frozen_inputs is not None:
            inputs = dict(frozen_inputs)
            error = inputs.get("unavailable")
            if error:
                unavailable = ExpressionInputsUnavailable(error["missing"], error.get("detail", ""))
        elif self._expression_inputs is not None:
            try:
                inputs = dict(self._expression_inputs({**b_dict, "decision_symbols": [symbol]}) or {})
            except ExpressionInputsUnavailable as exc:
                log.warning("expression inputs unavailable for %s: %s", symbol, exc)
                unavailable = exc
                inputs = {}
        else:
            inputs = dict(metadata.get("expression_inputs") or {})
        book = dict(inputs.get("persona_book") or {})
        budget = dict(inputs.get("risk_budget") or {})
        event_time = str(market_input.get("event_time") or "").strip()
        price_date = event_time[:10] or None
        builder = self._candidates_builder or build_candidates
        candidates: list[dict[str, Any]] = []
        try:
            if unavailable is not None:
                raise unavailable
            candidates = builder(
                underlying,
                now_iso[:10],
                book,
                budget,
                cash_price=float(closes[-1]),
                cash_price_date=price_date,
                normalized_root=os.getenv(SSF_NORMALIZED_ROOT_ENV) or None,
                decision_id=decision_id,
            )
        except ExpressionInputsUnavailable:
            candidates = []
        except Exception as exc:  # noqa: BLE001 - candidate failure fails closed to a NoTrade
            log.warning("expression candidates unavailable for %s: %s", symbol, exc)
            candidates = []
        decision_view = {
            "decision_id": decision_id,
            "underlying": underlying,
            "direction": view["direction"],
            "strength": view.get("strength"),
        }
        params = dict(strategy_artifact["expression_policy"].get("parameters") or {})
        policy_kind = strategy_artifact["expression_policy"]["kind"]
        if policy_kind == expression_policy.TARGET_POLICY_KIND:
            decision_view["target_notional"] = (allocation or {}).get("targets", {}).get(symbol, -1)
            if reconcile_instrument_id:
                decision_view["reconcile_instrument_id"] = reconcile_instrument_id
        if unavailable is not None:
            # The limits or the book could not be read: a real NoTrade naming
            # the missing input, never a misleading gross_limit binding.
            record = (expression_policy.target_inputs_unavailable_no_trade(
                decision_view, unavailable.missing, unavailable.detail, params)
                if policy_kind == expression_policy.TARGET_POLICY_KIND else
                expression_policy.budget_unavailable_no_trade(
                    decision_view, unavailable.missing, unavailable.detail))
        elif policy_kind == expression_policy.TARGET_POLICY_KIND:
            record = expression_policy.decide_for_policy(
                policy_kind, decision_view, candidates, book, budget, params)
        else:
            record = expression_policy.decide_validated(
                decision_view,
                candidates,
                book,
                budget,
                params,
                decider=self._decider or expression_policy.decide,
            )
        if view.get("exit_reason") and record.get("reason_code") != "close_leg":
            # An exit may only reduce an actual held instrument. A stale feed
            # position must never turn removal from a pool into a fresh short.
            record = expression_policy.budget_unavailable_no_trade(
                decision_view, "held_position", "candidate pool exit has no validated close leg",
            )
        chosen_candidate = next(
            (c for c in candidates if c.get("instrument_id") == record.get("instrument_id")),
            {},
        )
        pre_trade_sizing = None
        if unavailable is None:
            try:
                pre_trade_sizing = expression_policy.compact_pre_trade_sizing(
                    expression_policy.evaluate_pre_trade_sizing(
                        decision_view,
                        candidates,
                        book,
                        budget,
                        params,
                        policy_kind=policy_kind,
                        decision=record,
                    )
                )
            except Exception:
                pre_trade_sizing = None
        return {
            "view": {
                **decision_view,
                "momentum": view.get("momentum"),
                "kind": chosen_candidate.get("kind"),
                "multiplier": chosen_candidate.get("multiplier"),
            },
            "decision": record,
            "pre_trade_sizing": pre_trade_sizing,
            # Exactly what the policy was given, so expression_replay input can
            # be rebuilt from recorded events (dev plan section 6).
            "replay_input": {
                "decision_id": decision_id,
                "view": dict(decision_view),
                "candidates": [dict(c) for c in candidates],
                "book_before": book,
                "budget": budget,
                "parameters": params,
                **({"policy_kind": policy_kind, "bar_allocation": allocation,
                    **({"inputs_unavailable": {"missing": unavailable.missing, "detail": unavailable.detail}}
                       if unavailable is not None else {})}
                   if policy_kind == expression_policy.TARGET_POLICY_KIND else {}),
            },
        }

    def _target_portfolio(self, artifact, binding, metadata, now_iso, *, pinned_minimum):
        """Freeze a bar's book/budget, net every underlying, then size deltas."""
        from services.registry.candidate_pool import MARKET_FEATURE_KEY, canonical_symbol
        from services.registry.portfolio_envelope import evaluate_portfolio_bar, uses_target_positions
        from services.execution.lean_runtime.expression_policy import allocate_targets
        from services.execution.lean_runtime.instrument_candidates import normalize_underlying_code

        from services.registry.portfolio_envelope import is_screened
        features = {**(metadata.get("features") or {}), **(binding.get("features") or {})}
        screened = any(is_screened(m["artifact"]) for m in artifact["strategy_logic"]["members"])
        snapshots = binding.get("market_inputs") or metadata.get("market_inputs")
        if not isinstance(snapshots, Mapping) or not snapshots:
            # A one-underlying target envelope still requires an explicit bar.
            one = binding.get("market_input")
            snapshots = {one["symbol"]: one} if isinstance(one, Mapping) and one.get("symbol") else {}
        source_admitted = not snapshots
        derived: set[str] = set()
        try:
            if self._expression_inputs is not None:
                inputs = dict(self._expression_inputs(
                    {**binding, "decision_symbols": None if screened else list(artifact["parameters"]["symbols"])}) or {})
            else:
                inputs = dict(metadata.get("expression_inputs") or {})
        except ExpressionInputsUnavailable as exc:
            inputs = {"unavailable": {"missing": exc.missing, "detail": exc.detail}}
        inputs = copy.deepcopy(inputs)
        if source_admitted and screened:
            from services.execution.lean_runtime.pool_market_inputs import market_snapshots
            day = _taipei_day(now_iso)
            if features.get(MARKET_FEATURE_KEY) is None:
                features[MARKET_FEATURE_KEY] = self._obtain_candidate_pool_market(artifact, day)
            snapshots = market_snapshots(features[MARKET_FEATURE_KEY], day, now_iso)
            derived = set(snapshots)
            # Symbols the envelope or the member virtual holdings need outside the market
            # still come from Source, admitted at one common bar.
            extra = [c for c in dict.fromkeys(
                [canonical_symbol(x) for x in artifact["parameters"]["symbols"]]
                + [canonical_symbol(str(p["underlying"]) + ".TW") if "." not in str(p["underlying"])
                   else canonical_symbol(str(p["underlying"]))
                   for p in inputs.get("persona_book", {}).get("positions", []) if int(p.get("units") or 0) > 0])
                if c not in snapshots]
            if extra:
                admitted = self._obtain_pool_market_inputs(
                    artifact, binding, metadata, now_iso, pinned_minimum=pinned_minimum, symbols=extra)
                snapshots = {**snapshots, **{s_: {**v, "event_time": f"{day}T00:00:00+08:00"} for s_, v in admitted.items()}}
        elif source_admitted:
            snapshots = self._obtain_pool_market_inputs(
                artifact, binding, metadata, now_iso, pinned_minimum=pinned_minimum)
        elif screened and features.get(MARKET_FEATURE_KEY) is None:
            features[MARKET_FEATURE_KEY] = self._obtain_candidate_pool_market(artifact, _taipei_day(now_iso))
        keyed = {}
        try:
            for symbol, snapshot in snapshots.items():
                canonical = canonical_symbol(symbol)
                if canonical in keyed:
                    raise ValueError("duplicate portfolio underlying aliases")
                row_binding = {**binding, "symbol": canonical,
                               "market_input": {**snapshot, "symbol": canonical},
                               "features": features}
                row_metadata = metadata
                if canonical in derived:
                    row_binding.pop("market_data_policy", None)
                    row_metadata = {k: v for k, v in metadata.items() if k != "market_data_policy"}
                keyed[canonical] = _market_input_for_binding(
                    row_binding, row_metadata, strategy_artifact=artifact,
                    pinned_minimum=pinned_minimum, now_iso=now_iso)
            positions = inputs.get("persona_book", {}).get("positions", [])
            by_code = {normalize_underlying_code(symbol): symbol for symbol in keyed}
            held = [by_code.get(str(p["underlying"]), str(p["underlying"]) + ".TW")
                    for p in positions if int(p.get("units") or 0) > 0]
            results = evaluate_portfolio_bar(
                artifact, keyed, market=features.get(MARKET_FEATURE_KEY), held_symbols=held)
            views = {symbol: result["view"] for symbol, result in results.items()}
            target_policy = uses_target_positions(artifact)
            try:
                allocation = allocate_targets(views, inputs.get("risk_budget", {}),
                                              artifact.get("expression_policy", {}).get("parameters", {}))
            except (ValueError, ArithmeticError) as exc:
                allocation = {"targets": {}, "unavailable_reason": str(exc), "views": views}
            decisions = []
            for symbol, result in results.items():
                held_legs = [p for p in positions if str(p["underlying"]) == normalize_underlying_code(symbol)
                             and int(p.get("units") or 0) > 0]
                target = allocation["targets"].get(symbol, -1)
                held_notional = sum(float(p.get("notional") or 0) for p in held_legs)
                closing = target_policy and (result["view"]["direction"] == "FLAT"
                           or any(p["direction"] != result["view"]["direction"] for p in held_legs)
                           or (target >= 0 and held_notional > target))
                selectors = sorted({p["instrument_id"] for p in held_legs}) if closing and len(held_legs) > 1 else [None]
                for selector in selectors:
                    row_binding = {**binding, "symbol": symbol, "features": features,
                                   "market_input": {**keyed[symbol], "symbol": symbol}}
                    if source_admitted:
                        # Admitted once, at the common bar, against the Source snapshot itself;
                        # the normalized row must not be re-admitted as if it were that snapshot.
                        row_binding.pop("market_data_policy", None)
                        row_binding["metadata"] = {k: v for k, v in metadata.items() if k != "market_data_policy"}
                    out = self(row_binding, now_iso, _portfolio_symbol=symbol,
                               _portfolio_result=result, _allocation=allocation if target_policy else None,
                               _frozen_inputs=inputs, _reconcile_instrument_id=selector)
                    decisions.append(out)
            return {"portfolio_decisions": decisions}
        except (ValueError, TypeError, KeyError) as exc:
            code = "market_input_missing" if "snapshot missing" in str(exc) else "market_input_invalid"
            raise SignalDecisionUnavailable(code, str(exc)) from exc

    @staticmethod
    def _obtain_candidate_pool_market(artifact, decision_day=None):
        """Governed whole market (candidate_pool_market.v1) from Source; never synthesized here."""
        from services.execution.lean_runtime.pool_market_inputs import (
            PoolMarketInputsUnavailable, fetch_candidate_pool_market, screen_inputs,
        )

        url = os.getenv("PANTHEON_SOURCE_INGEST_URL") or os.getenv("PANTHEON_SOURCE_INGEST_API_URL") or ""
        inputs = screen_inputs(artifact)
        key = (url, decision_day, json.dumps(inputs, sort_keys=True))
        cached = _POOL_MARKET_CACHE.get(key)
        if cached is not None and time.monotonic() - cached[0] < _POOL_MARKET_TTL_SECONDS:
            return cached[1]
        try:
            market = dict(fetch_candidate_pool_market(url, inputs, decision_day=decision_day))
        except PoolMarketInputsUnavailable as exc:
            raise SignalDecisionUnavailable(exc.code, exc.detail) from exc
        # A screen needs the whole market once per completed daily bar, not on every tick.
        _POOL_MARKET_CACHE.clear()
        _POOL_MARKET_CACHE[key] = (time.monotonic(), market)
        return market

    @staticmethod
    def _obtain_pool_market_inputs(artifact, binding, metadata, now_iso, *, pinned_minimum, symbols=None):
        """Production source of an envelope's bar: one admitted Source snapshot per symbol.

        Only reached when the binding carries no inline inputs. A symbol that fails
        admission, or symbols at different bars, raise so the whole pool records
        no decision for the bar rather than netting a partial book.
        """
        from services.execution.lean_runtime.pool_market_inputs import (
            PoolMarketInputsUnavailable, envelope_symbols, obtain_envelope_market_inputs,
        )

        policy = _market_input_policy(binding, metadata, pinned_minimum=pinned_minimum)
        if policy is None:
            raise SignalDecisionUnavailable(
                "market_input_missing",
                f"binding {binding.get('binding_id') or '<unknown>'} has no RuntimeBinding market_data_policy",
            )
        try:
            return obtain_envelope_market_inputs(
                list(symbols) if symbols is not None else envelope_symbols(artifact),
                source_ingest_url=(os.getenv("PANTHEON_SOURCE_INGEST_URL")
                                   or os.getenv("PANTHEON_SOURCE_INGEST_API_URL") or "").rstrip("/"),
                max_age_seconds=policy["max_age_seconds"],
                minimum_closes=policy["minimum_closes"],
                now_iso=now_iso,
                binding_id=str(binding.get("binding_id") or "") or None,
            )
        except PoolMarketInputsUnavailable as exc:
            raise SignalDecisionUnavailable(exc.code, exc.detail) from exc

    @staticmethod
    def _expression_base_view(view: Mapping[str, Any], decision_id: str, symbol: str) -> dict[str, Any]:
        from services.execution.lean_runtime.instrument_candidates import normalize_underlying_code

        return {
            "decision_id": decision_id,
            "underlying": normalize_underlying_code(symbol),
            "direction": view["direction"],
            "strength": view.get("strength"),
            "momentum": view.get("momentum"),
        }

    def __call__(self, binding: Any, now_iso: str, *, _portfolio_symbol: str | None = None,
                 _screen_view: Mapping[str, Any] | None = None,
                 _portfolio_result: Mapping[str, Any] | None = None,
                 _allocation: Mapping[str, Any] | None = None,
                 _frozen_inputs: Mapping[str, Any] | None = None,
                 _reconcile_instrument_id: str | None = None) -> dict[str, Any]:
        b_dict = _binding_dict_from_obj(binding)
        binding_id = _required_binding_text(b_dict, "binding_id")
        metadata = (
            b_dict.get("metadata")
            if isinstance(b_dict.get("metadata"), Mapping)
            else {}
        )
        artifact_id = _required_binding_text(b_dict, "artifact_id")
        artifact_version = _required_binding_text(b_dict, "artifact_version")
        strategy_id = str(
            b_dict.get("strategy_id") or metadata.get("strategy_id") or ""
        ).strip()
        if not strategy_id:
            raise SignalDecisionUnavailable(
                "artifact_identity_missing",
                f"binding {binding_id} has no strategy_id for artifact projection",
            )

        object_store = b_dict.get("object_store") or metadata.get("object_store")
        if object_store is None:
            raise SignalDecisionUnavailable(
                "artifact_store_missing",
                f"binding {binding_id} has no Object Store artifact projection",
            )

        expected_checksum = b_dict.get("artifact_checksum")
        if expected_checksum is None:
            expected_checksum = metadata.get("artifact_checksum")
        try:
            loaded = ArtifactLoader.from_runtime(object_store).load_exact(
                registry_id=artifact_id,
                strategy_id=strategy_id,
                version=artifact_version,
                execution_mode=ExecutionMode.PAPER,
                expected_checksum=expected_checksum,
            )
            payload = loaded.json_payload()
        except ArtifactLoadError as exc:
            raise SignalDecisionUnavailable(
                "artifact_unavailable",
                f"binding {binding_id} cannot load its approved artifact: {exc}",
            ) from exc

        strategy_artifact = payload.get("strategy_artifact", payload)
        if not isinstance(strategy_artifact, Mapping):
            raise SignalDecisionUnavailable(
                "artifact_payload_invalid",
                f"binding {binding_id} artifact payload has no StrategyArtifact object",
            )
        self._validate_artifact_identity(
            strategy_artifact,
            binding_id=binding_id,
            artifact_id=artifact_id,
            artifact_version=artifact_version,
            strategy_id=strategy_id,
        )

        algorithm_ref = strategy_artifact.get("algorithm_ref")
        interpreter = (
            str(algorithm_ref.get("logic_interpreter") or "").strip()
            if isinstance(algorithm_ref, Mapping)
            else ""
        )
        if interpreter not in self._SUPPORTED_INTERPRETERS:
            raise SignalDecisionUnavailable(
                "artifact_interpreter_unsupported",
                f"binding {binding_id} requested unsupported interpreter {interpreter!r}",
            )
        strategy_logic = strategy_artifact.get("strategy_logic")
        logic_kind = (
            str(strategy_logic.get("kind") or "").strip()
            if isinstance(strategy_logic, Mapping)
            else ""
        )
        if logic_kind not in self._SUPPORTED_STRATEGY_KINDS:
            raise SignalDecisionUnavailable(
                "artifact_interpreter_unsupported",
                f"binding {binding_id} requested unsupported strategy_logic kind {logic_kind!r}",
            )

        try:
            from services.registry.strategy_artifact import (
                StrategyArtifactValidationError,
                evaluate_strategy_action,
                strategy_artifact_minimum_closes,
                validate_strategy_artifact,
            )

            # Only the identity-checked Object Store payload can authorize a one-close
            # policy. Use the same member maximum for the pool read and each row.
            validate_strategy_artifact(strategy_artifact)
            pinned_minimum = strategy_artifact_minimum_closes(strategy_artifact)
        except (StrategyArtifactValidationError, KeyError, ValueError, TypeError) as exc:
            raise SignalDecisionUnavailable(
                "artifact_payload_invalid",
                f"binding {binding_id} StrategyArtifact validation failed: {exc}",
            ) from exc

        screened = logic_kind == "factor_rule_v1" and "screen" in strategy_logic
        if screened and _portfolio_symbol is None:
            from services.registry.candidate_pool import (
                MARKET_FEATURE_KEY, _market, canonical_symbol, evaluate_screened_views,
            )

            snapshots = b_dict.get("market_inputs") or metadata.get("market_inputs")
            if not isinstance(snapshots, Mapping) or not snapshots:
                raise SignalDecisionUnavailable("market_input_missing", "screen requires market_inputs for the governed market")
            try:
                features = {**(metadata.get("features") or {}), **(b_dict.get("features") or {})}
                _, market_symbols = _market(features.get(MARKET_FEATURE_KEY))
                keyed = {canonical_symbol(s): s for s in snapshots}
                if len(keyed) != len(snapshots) or set(keyed) != set(market_symbols):
                    raise ValueError("screen market_inputs must cover the complete governed market")
                if not all(isinstance(snapshots[s], Mapping) for s in snapshots):
                    raise ValueError("screen market_inputs must contain snapshot objects")
                stamps = {snapshots[s].get("event_time") for s in snapshots}
                if len(stamps) != 1 or not next(iter(stamps)):
                    raise ValueError("screen market_inputs require one common decision bar")
                positions = {s: snapshots[keyed[s]] for s in keyed}
                views = evaluate_screened_views(
                    strategy_artifact, features[MARKET_FEATURE_KEY], next(iter(stamps)), positions=positions,
                )
            except (ValueError, TypeError) as exc:
                raise SignalDecisionUnavailable("market_input_invalid", str(exc)) from exc
            decisions = []
            for symbol in sorted(keyed):
                member_binding = {**b_dict, "symbol": symbol, "features": features,
                                  "market_input": {**snapshots[keyed[symbol]], "symbol": symbol}}
                decisions.append(self(member_binding, now_iso, _portfolio_symbol=symbol, _screen_view=views[symbol]))
            return {"portfolio_decisions": decisions}

        if logic_kind == "persona_portfolio_v1":
            from services.registry.portfolio_envelope import uses_target_positions, is_screened
            if _portfolio_symbol is None and (
                uses_target_positions(strategy_artifact)
                or any(is_screened(m["artifact"]) for m in strategy_logic["members"])
            ):
                return self._target_portfolio(
                    strategy_artifact, b_dict, metadata, now_iso, pinned_minimum=pinned_minimum)
            symbols = strategy_artifact["parameters"]["symbols"]
            if len(symbols) > 1 and _portfolio_symbol is None:
                decisions = []
                snapshots = b_dict.get("market_inputs") or metadata.get("market_inputs")
                for underlying in symbols:
                    member_binding = {**b_dict, "symbol": underlying}
                    if isinstance(snapshots, Mapping):
                        if underlying not in snapshots:
                            raise SignalDecisionUnavailable(
                                "market_input_missing", f"portfolio snapshot missing for {underlying}"
                            )
                        member_binding["market_input"] = snapshots[underlying]
                    decisions.append(self(member_binding, now_iso, _portfolio_symbol=underlying))
                return {"portfolio_decisions": decisions}

        market_input = _market_input_for_binding(
            b_dict, metadata, strategy_artifact=strategy_artifact, pinned_minimum=pinned_minimum, now_iso=now_iso
        )
        if logic_kind == "persona_portfolio_v1" and (
            not market_input.get("event_time") or not market_input.get("source_ref")
        ):
            raise SignalDecisionUnavailable(
                "market_input_missing", "portfolio virtual marks require event_time and source_ref"
            )
        closes = market_input["closes"]
        features = market_input.get("features")
        decision_time = (
            market_input.get("event_time")
            or market_input.get("observed_at")
            or now_iso
        )
        if market_input.get("intraday_plan") is not None:
            # The real submission clock, not the bar end: a bar fetched and reconciled
            # after the close is visible only from its own availability stamp.
            decision_time = market_input["intraday_plan"]["decision_time"]
        holding_bars = market_input.get("holding_bars")
        current_direction = market_input.get("current_direction")
        try:
            from services.registry.factor_rule import (
                FactorRuleValidationError,
                assert_governed_feature_inputs,
                assert_governed_feature_observations,
            )

            assert_governed_feature_inputs(strategy_logic)
            if not screened:
                assert_governed_feature_observations(strategy_logic, features, decision_time)
        except FactorRuleValidationError as exc:
            raise SignalDecisionUnavailable(
                "feature_not_in_catalogue",
                f"binding {binding_id} factor rule input rejected: {exc}",
            ) from exc
        try:
            expression_enabled = (
                self._expression_on()
                and strategy_artifact.get("expression_policy") is not None
            )
            portfolio_result = None
            if logic_kind == "persona_portfolio_v1":
                from services.registry.portfolio_envelope import evaluate_portfolio_envelope

                portfolio_result = _portfolio_result or evaluate_portfolio_envelope(
                    strategy_artifact, closes, features=features, decision_time=decision_time,
                    symbol=market_input["symbol"],
                    holding_bars=holding_bars, current_direction=current_direction,
                )
                view = portfolio_result["view"]
                action = view["action"]
            elif screened and _screen_view is not None:
                view = dict(_screen_view)
                action = view["action"]
            elif expression_enabled or screened:
                from services.registry.strategy_artifact import evaluate_strategy_view

                view = evaluate_strategy_view(
                    strategy_artifact,
                    closes,
                    features=features,
                    decision_time=decision_time,
                    holding_bars=holding_bars,
                    current_direction=current_direction,
                    symbol=market_input["symbol"],
                )
                action = view["action"]
            else:
                view = None
                action = evaluate_strategy_action(
                    strategy_artifact,
                    closes,
                    features=features,
                    decision_time=decision_time,
                    holding_bars=holding_bars,
                    current_direction=current_direction,
                )
        except (StrategyArtifactValidationError, ValueError, TypeError) as exc:
            raise SignalDecisionUnavailable(
                "market_input_invalid",
                f"binding {binding_id} market input cannot be evaluated: {exc}",
            ) from exc

        parameters = strategy_artifact["parameters"]
        quantity = parameters.get("order_quantity")
        quantity_type = str(parameters.get("quantity_type") or "").strip().upper()
        if isinstance(quantity, bool) or not isinstance(quantity, (int, float)) or quantity <= 0:
            raise SignalDecisionUnavailable(
                "artifact_payload_invalid",
                f"binding {binding_id} artifact requires positive numeric order_quantity",
            )
        if not quantity_type:
            raise SignalDecisionUnavailable(
                "artifact_payload_invalid",
                f"binding {binding_id} artifact requires quantity_type",
            )

        symbol = _strategy_symbol(b_dict, strategy_artifact, market_input)
        tenant_id = str(
            b_dict.get("tenant_id")
            or metadata.get("tenant_id")
            or os.getenv("PANTHEON_TENANT_ID", "default")
        ).strip()
        environment = str(
            b_dict.get("environment")
            or b_dict.get("deployment_stage")
            or b_dict.get("deployment_mode")
            or metadata.get("environment")
            or "paper"
        ).strip().lower()
        if environment != "paper":
            raise SignalDecisionUnavailable(
                "binding_mode_invalid",
                f"binding {binding_id} is {environment!r}, expected 'paper'",
            )

        persona_capital_binding_id = b_dict.get("persona_capital_binding_id")
        direction = "SHORT" if action == "SELL" else "LONG"
        # The artifact declares its bar cadence, so one admitted bar of one exact
        # model is one decision regardless of how often the poll observes it.
        bar_key = _bar_identity(market_input, closes, parameters.get("bar_frequency"))
        decision_key = {
            "binding_id": binding_id,
            "artifact_registry_id": loaded.metadata["registry_id"],
            "artifact_version": artifact_version,
            "artifact_checksum": loaded.metadata["checksum"],
            "symbol": symbol,
            "bar": bar_key,
        }
        if _reconcile_instrument_id:
            decision_key["reconcile_instrument_id"] = _reconcile_instrument_id
        if _portfolio_result is not None:
            # Pool digests hash the daily_bars manifest, which is rewritten for an
            # unchanged bar (refresh, official write, corrections). They stay in the
            # decision metadata but must not change identity, so the key keeps the
            # empty form unscreened portfolio bindings already hosted with.
            decision_key["member_candidate_pool_digests"] = {}
        decision_digest = hashlib.sha256(
            json.dumps(decision_key, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        decision_id = f"dec-{binding_id}-{decision_digest[:24]}"

        def decision_id_for_bar(bar: str) -> str:
            """Id this binding's artifact gave the decision of an earlier daily bar."""
            digest = hashlib.sha256(
                json.dumps(
                    {**decision_key, "bar": bar}, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            ).hexdigest()
            return f"dec-{binding_id}-{digest[:24]}"

        out = {
            "decision_id": decision_id,
            "signal_id": f"sig-{decision_digest[:32]}",
            "strategy_id": strategy_id,
            "timestamp": now_iso,
            "symbol": symbol,
            "action": action,
            "direction": direction,
            "quantity": quantity,
            "quantity_type": quantity_type,
            "binding_id": binding_id,
            "runtime_id": _required_binding_text(b_dict, "runtime_id"),
            "capital_pool_id": _required_binding_text(b_dict, "capital_pool_id"),
            "run_id": f"run-{binding_id}-{decision_digest[:24]}",
            "tenant_id": tenant_id,
            "environment": environment,
            "source_worker": "paper-signal-producer",
            "metadata": {
                "tenant_id": tenant_id,
                "environment": environment,
                "persona_capital_binding_id": persona_capital_binding_id,
                "capital_pool_id": b_dict["capital_pool_id"],
                "artifact_id": artifact_id,
                "artifact_version": artifact_version,
                "artifact_checksum": loaded.metadata["checksum"],
                "artifact_registry_id": loaded.metadata["registry_id"],
                "artifact_interpreter": interpreter,
                "raw_symbol": str(market_input.get("symbol") or b_dict.get("symbol") or symbol),
                "market_input_ref": market_input.get("source_ref"),
                "market_input_observed_at": market_input.get("observed_at"),
                "market_input_snapshot_id": market_input.get("snapshot_id"),
                "market_input_event_time": market_input.get("event_time"),
                "market_input_bar": bar_key,
                "market_input_lineage": market_input.get("lineage"),
                **(
                    {"market_input_feature_keys": sorted(str(k) for k in features.keys())}
                    if isinstance(features, Mapping) and features
                    else {}
                ),
                "market_data": {
                    "close": closes[-1],
                    # The decision session's own open: the fill price of the previous session's
                    # decision for the member virtual books (shared next-open convention).
                    "open": _decision_bar_open(features),
                    "event_time": market_input.get("event_time"),
                    "source_ref": market_input.get("source_ref"),
                },
                "is_real_order": False,
                "is_real_capital": False,
            },
        }
        intraday_plan = market_input.get("intraday_plan")
        if intraday_plan is not None:
            out["metadata"]["market_input_bar_frequency"] = market_input["bar_frequency"]
            out["metadata"]["bar_availability_ts"] = market_input.get("bar_availability_ts")
            out["metadata"]["decision_time"] = intraday_plan["decision_time"]
            out["metadata"]["execution_target_bar_start"] = intraday_plan["execution_target_bar_start"]
            out["metadata"]["settlement_status"] = STATUS_PENDING
            out["metadata"]["settlement_mode"] = "delayed_simulated"
            out["intraday_settlement"] = pending_record(
                ExecutionPlan(**intraday_plan), decision_id=decision_id, symbol=symbol, direction=direction
            )
        elif (
            action in ("BUY", "SELL")
            # A flat or reduced target view is a HOLD action that the expression layer turns into a
            # close/trim order from the same decision-bar close: it settles at the next open too.
            or (expression_enabled and view is not None)
        ) and is_taiwan_venue_symbol(symbol) and (
            _declared_bar_frequency(strategy_artifact) in (None, DAILY_FREQUENCY)
        ):
            # Operator decision 2026-11-15 (option A): a daily decision computed from the close of
            # session D is parked and settled at the official open of D+1 like the intraday path.
            # It is never filled at D's close.  The gate backtest, pool admission replay and member
            # virtual books use the same convention (GATE-DAILY-NEXT-OPEN-REBASELINE-20261115).
            if not market_input.get("event_time") or not market_input.get("observed_at"):
                raise SignalDecisionUnavailable(
                    "daily_availability_missing",
                    f"binding {binding_id} daily decision needs the bar event_time and observed_at "
                    "to schedule the next-session open fill; no close fill is substituted",
                )
            try:
                daily_plan = plan_daily_next_open_decision(
                    event_time=market_input["event_time"],
                    bar_availability_ts=market_input["observed_at"],
                    decision_time=now_iso,
                )
            except IntradayWindowError as exc:
                raise SignalDecisionUnavailable(exc.reason, exc.detail) from exc
            out["metadata"]["bar_availability_ts"] = market_input.get("observed_at")
            out["metadata"]["decision_time"] = daily_plan.decision_time
            out["metadata"]["execution_target_bar_start"] = daily_plan.execution_target_bar_start
            out["metadata"]["settlement_status"] = STATUS_PENDING
            out["metadata"]["settlement_mode"] = "delayed_simulated"
            out["intraday_settlement"] = pending_record(
                daily_plan, decision_id=decision_id, symbol=symbol, direction=direction
            )
        if portfolio_result is not None:
            out["metadata"]["portfolio_member_views"] = {
                member["member_id"]: {
                    **{key: member[key] for key in (
                        "artifact_id", "version", "checksum", "risk_weight", "virtual_only"
                    )},
                    # Pool admission time pinned in the envelope (absent on older envelopes).
                    **({"joined_at": member["joined_at"]} if member.get("joined_at") else {}),
                    "view": portfolio_result["member_views"][member["member_id"]],
                    "underlying_count": len(member["artifact"]["parameters"]["symbols"]),
                }
                for member in strategy_logic["members"]
                if member["member_id"] in portfolio_result["member_views"]
            }
            if _portfolio_result is not None:
                out["metadata"]["member_candidate_pool_digests"] = portfolio_result["member_candidate_pool_digests"]
                out["metadata"]["member_candidate_pool_snapshots"] = portfolio_result["member_candidate_pool_snapshots"]
            if _allocation is not None:
                out["metadata"]["bar_allocation"] = _allocation
                out["metadata"]["target_expression_required"] = True
            out["metadata"]["portfolio_net_view"] = dict(portfolio_result["view"])
            out["metadata"]["portfolio_bar_frequency"] = parameters["bar_frequency"]
        if screened:
            out["metadata"]["candidate_pool_snapshot"] = view["candidate_pool_snapshot"]
            out["metadata"]["candidate_pool_digest"] = view["candidate_pool_digest"]
            out["metadata"]["candidate_pool_view"] = {
                k: v for k, v in view.items() if k != "candidate_pool_snapshot"
            }
        if expression_enabled and view is not None and is_taiwan_venue_symbol(symbol):
            # Lazy: the producer evaluates only after admission and a stored
            # record lookup, so a restart never re-runs builder or decider.
            out["expression"] = {
                "view": self._expression_base_view(view, decision_id, symbol),
                # Earlier daily bars are addressable by id; other cadences are
                # not graded because their bars are not one session each.
                "grading": (
                    {"closes": list(closes), "decision_id_for_bar": decision_id_for_bar}
                    if not screened and str(parameters.get("bar_frequency") or "").strip().lower()
                    in {"1d", "d", "1day", "daily"}
                    else None
                ),
                "evaluate": lambda: self._expression_step(
                    view=view,
                    decision_id=decision_id,
                    symbol=symbol,
                    closes=closes,
                    market_input=market_input,
                    strategy_artifact=strategy_artifact,
                    b_dict=b_dict,
                    metadata=metadata,
                    now_iso=now_iso,
                    allocation=_allocation,
                    frozen_inputs=_frozen_inputs,
                    reconcile_instrument_id=_reconcile_instrument_id,
                ),
            }
        return out

    @staticmethod
    def _validate_artifact_identity(
        artifact: Mapping[str, Any],
        *,
        binding_id: str,
        artifact_id: str,
        artifact_version: str,
        strategy_id: str,
    ) -> None:
        expected = {
            "artifact_id": artifact_id,
            "version": artifact_version,
            "strategy_id": strategy_id,
        }
        for field, expected_value in expected.items():
            actual = str(artifact.get(field) or "").strip()
            if actual != expected_value:
                raise SignalDecisionUnavailable(
                    "artifact_identity_mismatch",
                    f"binding {binding_id} expected {field}={expected_value!r}, got {actual or None!r}",
                )



def _decision_leg_count(decision: Mapping[str, Any]) -> int:
    """Signals one decision expands to (mirrors ``signal_producer._decision_targets``)."""
    for key in ("signals", "signal_targets", "targets"):
        explicit = decision.get(key)
        if isinstance(explicit, Sequence) and not isinstance(explicit, (str, bytes)):
            return max(1, len(explicit))
    for key in ("target_weights", "targetWeights"):
        weights = decision.get(key)
        if isinstance(weights, Mapping):
            return max(1, len(weights))
    return 1


def _bar_identity(market_input: Mapping[str, Any], closes: Sequence[float], bar_frequency: Any) -> str:
    """Identity of the latest admitted bar, independent of when it was observed.

    Daily artifacts key on the bar's calendar date; other cadences key on the
    exact ``event_time``.  Inline inputs without an ``event_time`` are keyed by
    their close series, so identical observations stay one bar.
    """

    event_time = str(market_input.get("event_time") or "").strip()
    if not event_time:
        series = json.dumps([float(close) for close in closes], separators=(",", ":"))
        return f"closes:{hashlib.sha256(series.encode('utf-8')).hexdigest()[:16]}"
    if str(bar_frequency or "").strip().lower() in {"1d", "d", "1day", "daily"}:
        try:
            return datetime.fromisoformat(event_time.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            return event_time
    return event_time


def _required_binding_text(binding: Mapping[str, Any], field: str) -> str:
    value = str(binding.get(field) or "").strip()
    if not value:
        binding_id = str(binding.get("binding_id") or "<unknown>")
        raise SignalDecisionUnavailable(
            "binding_identity_missing",
            f"binding {binding_id} has no {field}",
        )
    return value


_US_MARKET_TOKENS = {
    "US",
    "USA",
    "UNITED STATES",
    "UNITED_STATES",
    "SMART",
    "NASDAQ",
    "NYSE",
    "ARCA",
    "BATS",
    "AMEX",
}

_TW_MARKET_TOKENS = {
    "TW",
    "TWSE",
    "TAIWAN",
    "TPEX",
    "TWO",
    "TSE",
    "OTC",
    "TAIFEX",
}

_CRYPTO_MARKET_TOKENS = {
    "CRYPTO",
    "KRAKEN",
    "BINANCE",
    "COINBASE",
}

_FX_MARKET_TOKENS = {
    "FX",
    "FOREX",
    "OANDA",
}


def _classify_market_token(token: Any) -> str | None:
    """Classify an explicit market token or venue into a canonical market category."""
    if not token or not isinstance(token, str):
        return None
    raw = token.strip().lstrip(".").upper()
    if not raw:
        return None
    if raw in _US_MARKET_TOKENS:
        return "US"
    if raw in _TW_MARKET_TOKENS:
        return "TW"
    if raw in _CRYPTO_MARKET_TOKENS:
        return "CRYPTO"
    if raw in _FX_MARKET_TOKENS:
        return "FX"
    return None


def _intrinsic_symbol_market(symbol: str) -> str | None:
    """Detect intrinsic market from dotted suffix or known crypto pair format."""
    s = str(symbol or "").strip()
    if "." in s:
        suffix = s.rsplit(".", 1)[1]
        classified = _classify_market_token(suffix)
        if classified is not None:
            return classified
        if is_taiwan_venue_symbol(s):
            return "TW"

    upper = s.upper().replace("/", "")
    for quote in _CRYPTO_QUOTES:
        if upper.endswith(quote) and len(upper) > len(quote):
            return "CRYPTO"

    return None


def _extract_explicit_venue(*sources: Mapping[str, Any] | None) -> str | None:
    """Extract an explicit venue code from market contexts if present."""
    for src in sources:
        if not src or not isinstance(src, Mapping):
            continue
        for key in ("venue", "exchange", "market_code"):
            val = src.get(key)
            if val and isinstance(val, str) and val.strip():
                return val.strip().upper()
        meta = src.get("metadata")
        if isinstance(meta, Mapping):
            for key in ("venue", "exchange", "market_code"):
                val = meta.get(key)
                if val and isinstance(val, str) and val.strip():
                    return val.strip().upper()
        params = src.get("parameters")
        if isinstance(params, Mapping):
            for key in ("venue", "exchange", "market_code"):
                val = params.get(key)
                if val and isinstance(val, str) and val.strip():
                    return val.strip().upper()
    return None


def _collect_explicit_market_contexts(
    binding: Mapping[str, Any],
    strategy_artifact: Mapping[str, Any],
    market_input: Mapping[str, Any],
    *,
    binding_id: str = "<unknown>",
) -> tuple[dict[str, list[str]], str | None]:
    """Collect authoritative explicit market fields ('market', 'venue', 'market_code', 'exchange', 'country')."""
    market_origins: dict[str, list[str]] = {}

    def _process_field(val: Any, origin_desc: str) -> None:
        if val is None:
            return
        if isinstance(val, str):
            clean = val.strip()
            if not clean:
                return
            market_cat = _classify_market_token(clean)
            if market_cat is None:
                raise SignalDecisionUnavailable(
                    "market_context_unsupported",
                    f"binding {binding_id} has unsupported explicit market context: {origin_desc}={clean!r}",
                )
            market_origins.setdefault(market_cat, []).append(f"{origin_desc}={clean!r}")
        else:
            raise SignalDecisionUnavailable(
                "market_context_unsupported",
                f"binding {binding_id} has invalid explicit market context: {origin_desc}={val!r}",
            )

    # 1. From binding (top-level and metadata)
    for k in ("market", "venue", "market_code", "exchange", "country"):
        if k in binding:
            _process_field(binding.get(k), f"binding.{k}")

    b_meta = binding.get("metadata")
    if isinstance(b_meta, Mapping):
        for k in ("market", "venue", "market_code", "exchange", "country"):
            if k in b_meta:
                _process_field(b_meta.get(k), f"binding.metadata.{k}")

    # 2. From strategy_artifact (parameters and metadata)
    params = strategy_artifact.get("parameters")
    if isinstance(params, Mapping):
        for k in ("market", "venue", "market_code", "exchange", "country"):
            if k in params:
                _process_field(params.get(k), f"artifact.parameters.{k}")

    art_meta = strategy_artifact.get("metadata")
    if isinstance(art_meta, Mapping):
        for k in ("market", "venue", "market_code", "exchange", "country"):
            if k in art_meta:
                _process_field(art_meta.get(k), f"artifact.metadata.{k}")

    # 3. From market_input (top-level)
    for k in ("market", "venue", "market_code", "exchange", "country"):
        if k in market_input:
            _process_field(market_input.get(k), f"market_input.{k}")

    explicit_venue = _extract_explicit_venue(market_input, binding, params, b_meta, art_meta)
    return market_origins, explicit_venue


_POOL_MARKET_CACHE: dict = {}
_POOL_MARKET_TTL_SECONDS = 900


def _taipei_day(now_iso: str) -> str:
    stamp = datetime.fromisoformat(str(now_iso).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone(timedelta(hours=8))).date().isoformat()


def _market_input_for_binding(
    binding: Mapping[str, Any],
    metadata: Mapping[str, Any],
    *,
    strategy_artifact: Mapping[str, Any] | None = None,
    pinned_minimum: int | None = None,
    now_iso: str,
) -> dict[str, Any]:
    """Resolve a paper market input without a provider or static-close fallback.

    A RuntimeBinding that asks the worker to fetch market input must name the
    Source-owned ``latest_stored_normalized`` policy.  The only network request
    is then to Source's single read-only snapshot endpoint.  Inline
    ``market_input`` remains an explicit test/compatibility input, but the old
    ``recent_closes`` fallback is intentionally not accepted.
    """

    raw = binding.get("market_input") or metadata.get("market_input")
    policy = _market_input_policy(binding, metadata, pinned_minimum=pinned_minimum)
    declared_frequency = _declared_bar_frequency(strategy_artifact)
    intraday_frequency = declared_frequency if is_intraday_frequency(declared_frequency) else None
    if raw is None:
        if policy is None:
            binding_id = str(binding.get("binding_id") or "<unknown>")
            raise SignalDecisionUnavailable(
                "market_input_missing",
                f"binding {binding_id} has no RuntimeBinding market_data_policy",
            )
        source_ingest_url = (
            os.getenv("PANTHEON_SOURCE_INGEST_URL")
            or os.getenv("PANTHEON_SOURCE_INGEST_API_URL")
            or ""
        ).rstrip("/")
        symbol = str(binding.get("symbol") or metadata.get("symbol") or "").strip()
        if not symbol and strategy_artifact:
            params = strategy_artifact.get("parameters")
            if isinstance(params, Mapping):
                syms = params.get("symbols")
                if isinstance(syms, Sequence) and not isinstance(syms, (str, bytes)) and syms:
                    symbol = str(syms[0]).strip()
        if not source_ingest_url:
            raise SignalDecisionUnavailable(
                "market_input_unavailable",
                "PANTHEON_SOURCE_INGEST_URL is required by the RuntimeBinding market_data_policy",
            )
        if not symbol:
            raise SignalDecisionUnavailable(
                "market_input_missing",
                f"binding {binding.get('binding_id') or '<unknown>'} has no market symbol",
            )
        try:
            import json
            import urllib.parse
            import urllib.request

            url = (
                f"{source_ingest_url}/api/source-ingest/snapshots/latest"
                f"?symbol={urllib.parse.quote(symbol, safe='')}"
            )
            if intraday_frequency is None and policy["minimum_closes"] > 60:
                # SOURCE-SNAPSHOT-MIN-CLOSES-WINDOW: only a plan needing more than the snapshot's 60
                # closes asks Source for the older part; <=60 URLs stay byte-identical.
                url += f"&min_closes={int(policy['minimum_closes'])}"
            if intraday_frequency is not None:
                # Daily URLs stay byte-identical; only a declared intraday cadence
                # asks for the dataset-isolated minute snapshot.
                url += f"&frequency={urllib.parse.quote(intraday_frequency, safe='')}"
            req = urllib.request.Request(
                url,
                headers={"Accept": "application/json"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            if intraday_frequency is not None and getattr(exc, "code", None) == 404:
                raise SignalDecisionUnavailable(
                    "intraday_bar_missing",
                    f"no reconciled {intraday_frequency} bar is stored for {symbol}; "
                    "no previous, daily or synthetic bar is substituted",
                ) from exc
            raise SignalDecisionUnavailable(
                "market_input_unavailable",
                f"Source stored snapshot is unavailable for {symbol}: {exc}",
            ) from exc
        if not isinstance(payload, Mapping):
            raise SignalDecisionUnavailable(
                "market_input_invalid",
                f"Source stored snapshot for {symbol} is not an object",
            )
        raw = payload

    if not isinstance(raw, Mapping):
        binding_id = str(binding.get("binding_id") or "<unknown>")
        raise SignalDecisionUnavailable(
            "market_input_missing",
            f"binding {binding_id} has no market_input.closes snapshot",
        )
    if raw.get("reason") == "history_insufficient":
        raise SignalDecisionUnavailable(
            "market_input_insufficient",
            f"binding {binding.get('binding_id') or '<unknown>'} requires {raw.get('requested')} closes, "
            f"Source has {raw.get('available')} from {raw.get('first_available_date')}: {raw.get('detail')}",
        )
    closes = raw.get("closes")
    if (
        not isinstance(closes, Sequence)
        or isinstance(closes, (str, bytes))
        or not closes
    ):
        binding_id = str(binding.get("binding_id") or "<unknown>")
        raise SignalDecisionUnavailable(
            "market_input_missing",
            f"binding {binding_id} has no market_input.closes snapshot",
        )
    minimum_closes = policy["minimum_closes"] if policy is not None else 1
    if len(closes) < minimum_closes:
        binding_id = str(binding.get("binding_id") or "<unknown>")
        raise SignalDecisionUnavailable(
            "market_input_insufficient",
            f"binding {binding_id} requires {minimum_closes} closes, got {len(closes)}",
        )
    try:
        normalized_closes = [float(close) for close in closes]
    except (TypeError, ValueError) as exc:
        raise SignalDecisionUnavailable(
            "market_input_invalid",
            f"binding {binding.get('binding_id') or '<unknown>'} market closes are not numeric",
        ) from exc
    if any(not math.isfinite(close) or close <= 0 for close in normalized_closes):
        raise SignalDecisionUnavailable(
            "market_input_invalid",
            f"binding {binding.get('binding_id') or '<unknown>'} market closes must be positive",
        )

    requested_symbol = str(binding.get("symbol") or metadata.get("symbol") or "").strip()
    if not requested_symbol and strategy_artifact:
        params = strategy_artifact.get("parameters")
        if isinstance(params, Mapping):
            syms = params.get("symbols")
            if isinstance(syms, Sequence) and not isinstance(syms, (str, bytes)) and syms:
                requested_symbol = str(syms[0]).strip()
    snapshot_symbol = str(raw.get("symbol") or requested_symbol).strip()
    if requested_symbol and snapshot_symbol and snapshot_symbol != requested_symbol:
        raise SignalDecisionUnavailable(
            "market_input_invalid",
            f"Source snapshot symbol {snapshot_symbol!r} does not match binding symbol {requested_symbol!r}",
        )
    _assert_snapshot_frequency_isolation(raw, declared_frequency, binding)
    intraday_plan = None
    if intraday_frequency is not None:
        intraday_plan = _admit_intraday_snapshot(
            raw, binding, metadata, strategy_artifact, intraday_frequency, now_iso
        )
    if policy is not None and intraday_frequency is None:
        decision = admit_market_snapshot(
            raw,
            expected_symbol=requested_symbol or None,
            max_age_seconds=policy["max_age_seconds"],
            minimum_closes=policy["minimum_closes"],
            now_iso=now_iso,
            binding_id=str(binding.get("binding_id") or "<unknown>"),
        )
        if not decision.admitted:
            raise SignalDecisionUnavailable(
                decision.reason_code or "market_input_invalid",
                decision.detail or f"Snapshot admission rejected: {decision.reason_code}",
            )
    feature_map: dict[str, Any] = {}
    for feat_source in (
        metadata.get("features"),
        binding.get("features"),
        raw.get("features"),
    ):
        if isinstance(feat_source, Mapping):
            feature_map.update(dict(feat_source))
    for pv_key in (
        "open",
        "high",
        "low",
        "volume",
        "vwap",
        "TradeValue",
        "TradeVolume",
    ):
        if pv_key not in feature_map and raw.get(pv_key) is not None:
            feature_map[pv_key] = raw.get(pv_key)
    feature_map.setdefault("close", normalized_closes)
    if intraday_frequency is not None:
        _project_snapshot_closes_as_features(
            feature_map, strategy_artifact, intraday_frequency, normalized_closes, raw
        )

    return {
        "closes": normalized_closes,
        "features": feature_map,
        "holding_bars": raw.get("holding_bars", binding.get("holding_bars", metadata.get("holding_bars"))),
        "current_direction": raw.get(
            "current_direction",
            binding.get("current_direction", metadata.get("current_direction")),
        ),
        "symbol": snapshot_symbol or raw.get("symbol"),
        "source_ref": raw.get("source_ref"),
        "observed_at": raw.get("observed_at"),
        "snapshot_id": raw.get("snapshot_id"),
        "event_time": raw.get("event_time"),
        "lineage": raw.get("lineage"),
        "market": raw.get("market"),
        "venue": raw.get("venue"),
        "market_code": raw.get("market_code"),
        "exchange": raw.get("exchange"),
        "country": raw.get("country"),
        "bar_frequency": declared_frequency,
        **(
            {"intraday_plan": intraday_plan, "bar_availability_ts": raw.get("observed_at")}
            if intraday_plan is not None
            else {}
        ),
    }


def _project_snapshot_closes_as_features(
    feature_map: dict[str, Any],
    strategy_artifact: Mapping[str, Any] | None,
    frequency: str,
    closes: Sequence[float],
    raw: Mapping[str, Any],
) -> None:
    """Tag the stored snapshot closes as PIT observations for minute ``close`` inputs.

    The public snapshot carries only ordered closes plus the real ``event_time`` (the
    last bar end) and ``observed_at`` (the reconciled availability stamp); it does not
    carry per-observation timestamps.  Only the last close, whose event time is real, is
    projected -- available from ``observed_at``, never earlier than the reconcile.  No
    earlier event time or session identity is invented, so inputs needing a longer
    history (and non-close fields / other datasets) stay absent and fail closed in the
    evaluator; such strategies must supply inline point-in-time features.
    """
    logic = (strategy_artifact or {}).get("strategy_logic") if isinstance(strategy_artifact, Mapping) else None
    inputs = logic.get("inputs") if isinstance(logic, Mapping) else None
    dataset = BAR_FREQUENCY_DATASETS.get(frequency)
    if not isinstance(inputs, Sequence) or not closes:
        return
    try:
        last_end = parse_ts(raw.get("event_time"), field="event_time")
        available = parse_ts(raw.get("observed_at"), field="observed_at").astimezone(TAIPEI_TZ).isoformat()
    except (IntradayWindowError, ValueError):
        return
    for item in inputs:
        if not isinstance(item, Mapping) or item.get("dataset") != dataset or item.get("field") != "close":
            continue
        name = str(item.get("name"))
        if name in feature_map:
            continue
        feature_map[name] = [
            {
                "event_time": last_end.astimezone(TAIPEI_TZ).isoformat(),
                "available_time": available,
                "value": float(closes[-1]),
                "dataset": dataset,
                "field": "close",
            }
        ]


def _declared_bar_frequency(strategy_artifact: Mapping[str, Any] | None) -> str | None:
    params = strategy_artifact.get("parameters") if isinstance(strategy_artifact, Mapping) else None
    value = params.get("bar_frequency") if isinstance(params, Mapping) else None
    text = str(value or "").strip().lower()
    return {"d": "1d", "1day": "1d", "daily": "1d"}.get(text, text) or None


def _assert_snapshot_frequency_isolation(
    raw: Mapping[str, Any], declared_frequency: str | None, binding: Mapping[str, Any]
) -> None:
    """A snapshot of one dataset can never feed a strategy declaring another frequency."""
    binding_id = str(binding.get("binding_id") or "<unknown>")
    carried = raw.get("dataset")
    if declared_frequency is None:
        expected = None
    else:
        expected = BAR_FREQUENCY_DATASETS.get(declared_frequency)
    if is_intraday_frequency(declared_frequency):
        if carried != expected:
            raise SignalDecisionUnavailable(
                "market_input_frequency_mismatch",
                f"binding {binding_id} declares {declared_frequency} ({expected}) but the "
                f"snapshot dataset is {carried!r}; no daily or other-frequency substitute",
            )
    elif carried not in (None, "", "tw_price_daily") and declared_frequency in (None, "1d"):
        raise SignalDecisionUnavailable(
            "market_input_frequency_mismatch",
            f"binding {binding_id} is daily but the snapshot dataset is {carried!r}",
        )


def _admit_intraday_snapshot(
    raw: Mapping[str, Any],
    binding: Mapping[str, Any],
    metadata: Mapping[str, Any],
    strategy_artifact: Mapping[str, Any] | None,
    frequency: str,
    now_iso: str,
) -> dict[str, Any]:
    """Next-session admission of a reconciled intraday bar (SD 6.4 step 3)."""
    params = (strategy_artifact or {}).get("parameters") or {}
    # The grading horizon is the artifact's own holding horizon in bars (hold_bars, the
    # factor-rule max_holding_bars parameter); one bar when the artifact declares none.
    horizon = params.get("hold_bars") or binding.get("horizon_bars") or metadata.get("horizon_bars") or 1
    try:
        plan = plan_next_session_decision(
            event_time=raw.get("event_time"),
            bar_availability_ts=raw.get("observed_at"),
            decision_time=now_iso,
            bar_frequency=frequency,
            horizon_bars=horizon,
        )
    except IntradayWindowError as exc:
        raise SignalDecisionUnavailable(exc.reason, exc.detail) from exc
    return plan.to_dict()


def _market_input_policy(
    binding: Mapping[str, Any],
    metadata: Mapping[str, Any],
    *,
    pinned_minimum: int | None,
) -> dict[str, int] | None:
    raw = binding.get("market_data_policy") or metadata.get("market_data_policy")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise SignalDecisionUnavailable(
            "market_input_policy_invalid",
            "RuntimeBinding market_data_policy must be an object",
        )
    owner = str(raw.get("owner") or raw.get("source") or "").strip()
    if owner != "source-ingest":
        raise SignalDecisionUnavailable(
            "market_input_policy_invalid",
            "RuntimeBinding market_data_policy must select owner 'source-ingest'",
        )
    contract = str(raw.get("contract") or "latest_stored_normalized").strip()
    if contract != "latest_stored_normalized":
        raise SignalDecisionUnavailable(
            "market_input_policy_invalid",
            "RuntimeBinding market_data_policy must select contract 'latest_stored_normalized'",
        )
    max_age_seconds = raw.get("max_age_seconds")
    minimum_closes = raw.get("minimum_closes", 2)
    if (
        isinstance(max_age_seconds, bool)
        or not isinstance(max_age_seconds, int)
        or max_age_seconds < 1
    ):
        raise SignalDecisionUnavailable(
            "market_input_policy_invalid",
            "RuntimeBinding market_data_policy.max_age_seconds must be a positive integer",
        )
    if (
        isinstance(minimum_closes, bool)
        or not isinstance(minimum_closes, int)
        or minimum_closes < 1
    ):
        raise SignalDecisionUnavailable(
            "market_input_policy_invalid",
            "RuntimeBinding market_data_policy.minimum_closes must be a positive integer",
        )
    # A smaller explicit window must never reduce the strategy's history.
    # Keep rejecting a one-close request unless the approved artifact proves it.
    if minimum_closes == 1 and pinned_minimum != 1:
        raise SignalDecisionUnavailable(
            "market_input_policy_invalid",
            "market_data_policy.minimum_closes=1 requires a pinned strategy needing only one close",
        )
    return {
        "max_age_seconds": max_age_seconds,
        "minimum_closes": max(minimum_closes, pinned_minimum) if pinned_minimum is not None else minimum_closes,
    }


def _strategy_symbol(
    binding: Mapping[str, Any],
    strategy_artifact: Mapping[str, Any],
    market_input: Mapping[str, Any],
) -> str:
    binding_id = str(binding.get("binding_id") or "<unknown>")

    # 1. Determine raw requested symbol
    symbol = str(market_input.get("symbol") or binding.get("symbol") or "").strip()
    parameters = strategy_artifact.get("parameters")
    symbols = parameters.get("symbols") if isinstance(parameters, Mapping) else None
    if not symbol and isinstance(symbols, Sequence) and not isinstance(symbols, (str, bytes)):
        symbol = str(symbols[0] if symbols else "").strip()
    if not symbol:
        raise SignalDecisionUnavailable(
            "market_input_missing",
            f"binding {binding_id} has no market symbol",
        )

    # 2. Raw symbol membership check against approved artifact parameters.symbols
    screened = "screen" in (strategy_artifact.get("strategy_logic") or {})
    from services.registry.portfolio_envelope import uses_target_positions, is_portfolio, is_screened
    screened_portfolio = is_portfolio(strategy_artifact) and any(
        is_screened(m["artifact"]) for m in strategy_artifact["strategy_logic"]["members"])
    if not screened and not screened_portfolio and not uses_target_positions(strategy_artifact) and isinstance(symbols, Sequence) and not isinstance(symbols, (str, bytes)):
        if symbol not in symbols:
            raise SignalDecisionUnavailable(
                "market_input_invalid",
                f"binding {binding_id} market symbol {symbol!r} is outside artifact symbols {list(symbols)!r}",
            )

    # 3. Check intrinsic symbol market and collect explicit market contexts
    intrinsic_market = _intrinsic_symbol_market(symbol)
    explicit_origins, explicit_venue = _collect_explicit_market_contexts(
        binding, strategy_artifact, market_input, binding_id=binding_id
    )

    if len(explicit_origins) > 1:
        details = "; ".join(f"{cat}: [{', '.join(origins)}]" for cat, origins in sorted(explicit_origins.items()))
        raise SignalDecisionUnavailable(
            "market_context_contradictory",
            f"binding {binding_id} has contradictory explicit market contexts: {details}",
        )

    explicit_l1 = next(iter(explicit_origins.keys())) if explicit_origins else None

    # 4. Determine target market
    if intrinsic_market is not None:
        if explicit_l1 and explicit_l1 != intrinsic_market:
            raise SignalDecisionUnavailable(
                "market_context_mismatch",
                f"binding {binding_id} symbol {symbol!r} intrinsic market {intrinsic_market!r} "
                f"contradicts explicit market context {explicit_l1!r}",
            )
        target_market = intrinsic_market
    else:
        # Bare symbol (no intrinsic market suffix): check explicit context
        if not explicit_l1:
            # Bare ticker with no explicit market context anywhere -> fail closed!
            raise SignalDecisionUnavailable(
                "market_context_missing",
                f"binding {binding_id} symbol {symbol!r} has no explicit market context and no intrinsic market suffix",
            )
        target_market = explicit_l1

    # 5. Normalize symbol based on target market using existing adapters
    resolved_symbol = symbol
    if target_market == "US":
        if "." in symbol:
            resolved_symbol = symbol
        else:
            try:
                native, venue = normalize_us_symbol(symbol, venue=explicit_venue)
                if venue in ("NASDAQ", "NYSE", "ARCA", "BATS", "AMEX"):
                    resolved_symbol = f"{native}.{venue}"
                else:
                    resolved_symbol = f"{native}.US"
            except ValueError as err:
                raise SignalDecisionUnavailable(
                    "market_symbol_unexecutable",
                    f"Failed to normalize US symbol {symbol!r}: {err}",
                ) from err
    elif target_market == "TW":
        if "." in symbol:
            resolved_symbol = symbol
        else:
            try:
                native, _ = normalize_taiwan_symbol(symbol, venue=explicit_venue)
                if explicit_venue and explicit_venue.upper() in _TAIWAN_VENUE_SUFFIXES:
                    resolved_symbol = f"{native}.{explicit_venue.upper()}"
                else:
                    resolved_symbol = f"{native}.TW"
            except ValueError as err:
                raise SignalDecisionUnavailable(
                    "market_symbol_unexecutable",
                    f"Failed to normalize Taiwan symbol {symbol!r}: {err}",
                ) from err
    elif target_market == "CRYPTO":
        clean = symbol.replace("/", "").strip().upper()
        if "." in clean:
            resolved_symbol = clean
        else:
            if explicit_venue and explicit_venue.upper() in ("KRAKEN", "COINBASE", "BINANCE"):
                resolved_symbol = f"{clean}.{explicit_venue.upper()}"
            else:
                resolved_symbol = clean
    elif target_market == "FX":
        clean = symbol.replace("/", "").strip().upper()
        if "." in clean:
            resolved_symbol = clean
        else:
            resolved_symbol = f"{clean}.FX"

    # 6. Verify executable by execution plane (Shioaji or LEAN symbol_parser)
    try:
        validate_executable_symbol(resolved_symbol)
    except (SymbolParseError, ValueError) as err:
        raise SignalDecisionUnavailable(
            "market_symbol_unexecutable",
            f"binding {binding_id} resolved symbol {resolved_symbol!r} is not executable: {err}",
        ) from err

    return resolved_symbol


def _binding_dict_from_obj(binding: Any) -> dict[str, Any]:
    if isinstance(binding, dict):
        return binding
    return {
        "binding_id": getattr(binding, "binding_id", ""),
        "runtime_id": getattr(binding, "runtime_id", None) or "rt-default",
        "capital_pool_id": getattr(binding, "capital_pool_id", "pool-default"),
        "artifact_id": getattr(binding, "artifact_id", "art-default"),
        "artifact_version": getattr(binding, "artifact_version", "1.0.0"),
        "persona_capital_binding_id": getattr(binding, "persona_capital_binding_id", "pcb-default-001"),
        "symbol": getattr(binding, "symbol", "AAPL.US"),
        "strategy_id": getattr(binding, "strategy_id", "smoke-strategy"),
        "tenant_id": getattr(binding, "tenant_id", "default"),
        "environment": getattr(binding, "environment", "paper"),
        "market": getattr(binding, "market", None),
        "venue": getattr(binding, "venue", None),
        "market_code": getattr(binding, "market_code", None),
        "exchange": getattr(binding, "exchange", None),
        "country": getattr(binding, "country", None),
        "metadata": getattr(binding, "metadata", None),
    }


TRADER_SERVANT_PAPER_BOOK_KIND = "trader_servant_paper_book"


def _is_trader_servant_paper_book_binding(binding: Any) -> bool:
    """True when the binding is a trader servant paper book (executes trader intents only)."""
    b_dict = _binding_dict_from_obj(binding)
    metadata = b_dict.get("metadata")
    if not isinstance(metadata, Mapping):
        return False
    return (
        str(metadata.get("book_kind") or "").strip() == TRADER_SERVANT_PAPER_BOOK_KIND
    )


def _recently_retired_paper_binding(binding: Mapping[str, Any], now: datetime) -> bool:
    if binding.get("status") != "retired" or binding.get("deployment_mode") != "paper":
        return False
    retired_at = parse_ts(binding.get("retired_at"), field="retired_at")
    return timedelta(0) <= now - retired_at < timedelta(days=PENDING_DISCOVERY_DAYS)


def _paper_signal_identity(
    signal: dict[str, Any],
    binding: Mapping[str, Any],
    now_iso: str,
) -> None:
    """Attach a valid paper journey envelope to a legacy pre-built signal."""
    metadata = signal.setdefault("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError("paper signal metadata must be an object")
    binding_metadata = binding.get("metadata") if isinstance(binding.get("metadata"), Mapping) else {}
    tenant_id = str(
        signal.get("tenant_id")
        or metadata.get("tenant_id")
        or binding.get("tenant_id")
        or binding_metadata.get("tenant_id")
        or os.getenv("PANTHEON_TENANT_ID", "default")
    ).strip()
    environment = str(
        signal.get("environment")
        or metadata.get("environment")
        or binding.get("environment")
        or binding.get("deployment_stage")
        or binding.get("deployment_mode")
        or binding_metadata.get("environment")
        or "paper"
    ).strip().lower()
    signal_id = str(signal.get("signal_id") or "").strip()
    if not signal_id:
        raise ValueError("paper signal_id is required")

    raw_envelope = signal.get("correlation_envelope") or metadata.get("correlation_envelope")
    try:
        if isinstance(raw_envelope, Mapping) and raw_envelope.get("journey_id"):
            envelope = validate_envelope(raw_envelope)
            if envelope["tenant_id"] != tenant_id:
                raise CorrelationEnvelopeError(
                    "tenant_id conflicts with correlation_envelope.tenant_id"
                )
            if envelope["environment"] != environment:
                raise CorrelationEnvelopeError(
                    "environment conflicts with correlation_envelope.environment"
                )
        else:
            if raw_envelope is not None and not isinstance(raw_envelope, Mapping):
                raise CorrelationEnvelopeError("correlation_envelope must be an object")
            upstream = dict(raw_envelope or {})
            upstream["tenant_id"] = tenant_id
            upstream["environment"] = environment
            envelope = mint_trade_envelope(
                upstream,
                producer="execution.paper-signal-producer",
                event_id=f"signal:{signal_id}",
                journey_id=str(signal.get("journey_id") or "").strip() or None,
                now=now_iso,
            )
    except CorrelationEnvelopeError as exc:
        raise ValueError(f"invalid paper signal correlation envelope: {exc}") from exc

    binding_id = str(signal.get("binding_id") or binding.get("binding_id") or "").strip()
    signal["tenant_id"] = tenant_id
    signal["environment"] = environment
    signal["journey_id"] = envelope["journey_id"]
    signal["correlation_envelope"] = envelope
    if not str(signal.get("run_id") or "").strip():
        signal["run_id"] = f"run-{binding_id}-{now_iso}"
    metadata.setdefault("tenant_id", tenant_id)
    metadata.setdefault("environment", environment)
    metadata.setdefault("journey_id", envelope["journey_id"])


COUNTERFACTUAL_ROWS_KEY = "instrument_counterfactual_rows"
COUNTERFACTUAL_GRADING_KEY = "instrument_counterfactual_grading"
GRADING_PENDING = "pending"
GRADING_DONE = "done"
GRADING_NOT_GRADABLE = "not_gradable"


def _grading_record_id(decision_id: str) -> str:
    """Terminal grading record (first write wins) of one recorded decision."""
    return f"{decision_id}#grading"


def _grading_attempt_id(decision_id: str, bar_day: "date") -> str:
    """One immutable pending-attempt record per decision and grading bar."""
    return f"{decision_id}#grading-attempt@{bar_day.isoformat()}"


def _grading_carry_id(decision_id: str, bar_day: "date") -> str:
    """Immutable record: this parked decision (on ``bar_day``) carries the rows of ``decision_id``."""
    return f"{decision_id}#grading-carry@{bar_day.isoformat()}"


def _carrier_still_holds(store: Any, carrier_id: str, graded_id: str) -> bool:
    """True while a parked carrier can still release ``graded_id``'s rows to grading.

    A carrier that has no pending record (dropped before the park completed or
    superseded), whose settlement expired, or whose pending record no longer lists
    the row, has released it back to grading.
    """
    from services.execution.lean_runtime.intraday_settlement import (
        ENQUEUED_RECORD_SUFFIX,
        PENDING_RECORD_SUFFIX,
        SETTLEMENT_RECORD_SUFFIX,
        STATUS_EXPIRED,
    )

    get = store.get_decision_record
    if get(carrier_id + ENQUEUED_RECORD_SUFFIX) is not None:
        return True  # the carrying order was admitted; its release marks the row
    pending = get(carrier_id + PENDING_RECORD_SUFFIX)
    if not isinstance(pending, Mapping):
        return False
    if not any(str(m[0]) == graded_id for m in pending.get("grading_marks") or ()):
        return False
    settled = get(carrier_id + SETTLEMENT_RECORD_SUFFIX)
    return not (isinstance(settled, Mapping) and settled.get("status") == STATUS_EXPIRED)


def _carried_by_parked_decision(
    store: Any, graded_id: str, *, bar_day: "date", grading_day: "date", carrier_decision_id: str
) -> bool:
    """Whether an earlier parked decision (not this one) still carries ``graded_id``'s rows."""
    from services.execution.lean_runtime.instrument_candidates import is_trading_day

    day = grading_day
    while day <= bar_day:
        if is_trading_day(day):
            record = store.get_decision_record(_grading_carry_id(graded_id, day))
            carrier = str(record.get("carrier_decision_id") or "") if isinstance(record, Mapping) else ""
            if carrier and carrier != carrier_decision_id and _carrier_still_holds(store, carrier, graded_id):
                return True
        day += timedelta(days=1)
    return False


def _bar_date(event_time: Any) -> "date | None":
    """Calendar date of an admitted bar's ``event_time`` in its own offset."""
    text = str(event_time or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _trading_days_between(first: "date", last: "date") -> int:
    """Number of trading-day steps from ``first`` forward to ``last``."""
    from services.execution.lean_runtime.instrument_candidates import is_trading_day

    steps = 0
    day = first
    while day < last:
        day += timedelta(days=1)
        if is_trading_day(day):
            steps += 1
    return steps


def _next_trading_day(day: "date") -> "date":
    from services.execution.lean_runtime.instrument_candidates import is_trading_day

    following = day + timedelta(days=1)
    while not is_trading_day(following):
        following += timedelta(days=1)
    return following


def _grade_one_decision(
    decision_id: str,
    stored: Mapping[str, Any],
    *,
    bar_day: "date",
    closes: Sequence[float],
    symbol_underlying: str,
    now_iso: str,
    normalized_root: str | None,
) -> tuple[str, str | None, list[dict[str, Any]]]:
    """Return ``(status, reason, rows)`` for one recorded decision.

    ``pending`` keeps the decision open for a later bar; ``not_gradable`` closes
    it with a reason; ``done`` carries the rows.  The rows come from
    ``expression_replay`` (one pnl formula, shared with the chosen leg).

    The grading session is the first trading session after the session whose
    close the decision priced from.  Its underlying close is the snapshot close
    of that session (``closes`` are consecutive daily closes ending at
    ``bar_day``) and each candidate contract's mark is the dataset daily
    settlement whose ``price_date`` is that session.
    """
    from services.execution.lean_runtime import expression_replay
    from services.execution.lean_runtime.expression_policy import is_no_trade
    from services.execution.lean_runtime.futures_session_inputs import (
        open_stock_future_positions,
        read_session_settlement_prices_for_open_futures,
    )

    replay_input = stored.get("replay_input")
    if not isinstance(replay_input, Mapping):
        return GRADING_NOT_GRADABLE, "replay_input_missing", []
    candidates = [dict(c) for c in replay_input.get("candidates") or [] if isinstance(c, Mapping)]
    view = dict(replay_input.get("view") or {})
    recorded = stored.get("record")
    if not candidates or not isinstance(recorded, Mapping):
        return GRADING_NOT_GRADABLE, "replay_input_incomplete", []
    if view.get("underlying") != symbol_underlying:
        return GRADING_NOT_GRADABLE, "underlying_differs_from_this_binding", []
    if not is_no_trade(recorded) and recorded.get("reason_code") == "close_leg":
        return GRADING_NOT_GRADABLE, "close_leg_has_no_entry_to_grade", []
    underlying_leg = next(
        (c for c in candidates if str(c.get("instrument_id", "")).startswith("eq:")), None
    )
    try:
        entry_day = date.fromisoformat(str((underlying_leg or {}).get("price_date") or ""))
    except ValueError:
        entry_day = None
    if underlying_leg is None or entry_day is None or underlying_leg.get("price") is None:
        return GRADING_NOT_GRADABLE, "underlying_entry_missing", []
    grading_day = _next_trading_day(entry_day)
    if bar_day < grading_day:
        return GRADING_PENDING, "grading_session_close_not_yet_admitted", []
    offset = _trading_days_between(grading_day, bar_day)
    if offset >= len(closes):
        return GRADING_NOT_GRADABLE, "grading_session_close_outside_snapshot_window", []
    underlying_close = float(closes[-1 - offset])

    marks: dict[str, list[float]] = {str(underlying_leg["instrument_id"]): [underlying_close]}
    futures = [c for c in candidates if str(c.get("instrument_id", "")).startswith("ssf:")]
    if futures:
        book = [{**c, "kind": "stock_future", "units": 1} for c in futures]
        session = read_session_settlement_prices_for_open_futures(
            open_stock_future_positions(book),
            grading_day,
            normalized_root=normalized_root,
            partition_horizon=now_iso[:10],
            historical_session=True,
        )
        prices = session["session_settlement_prices"]
        missing = [str(c["instrument_id"]) for c in futures if str(c["instrument_id"]) not in prices]
        if missing:
            reasons = session["session_settlement_price_reasons"]
            detail = "; ".join(f"{m}:{reasons.get(m, 'settlement_price_missing')}" for m in sorted(missing))
            return GRADING_PENDING, f"contract_settlement_unavailable: {detail}", []
        for candidate in futures:
            marks[str(candidate["instrument_id"])] = [float(prices[str(candidate["instrument_id"])])]

    record = {
        "decision_id": decision_id,
        "view": view,
        "candidates": candidates,
        "book_before": dict(replay_input.get("book_before") or {}),
        "budget": dict(replay_input.get("budget") or {}),
        "marks": marks,
    }
    result = expression_replay.replay([record], replay_input.get("parameters"))["decisions"][0]
    replayed = result["record"]
    if is_no_trade(replayed) != is_no_trade(recorded) or (
        not is_no_trade(recorded)
        and (
            replayed.get("instrument_id") != recorded.get("instrument_id")
            or int(replayed.get("units") or 0) != int(recorded.get("units") or 0)
        )
    ):
        return GRADING_NOT_GRADABLE, "replay_diverged_from_recorded_decision", []
    rows = expression_replay.counterfactual_rows(record, result)
    # Deterministic per decision: the event time of a row is its grading session, never the
    # time of whichever signal happens to carry it.
    return GRADING_DONE, None, [{**row, "graded_session": grading_day.isoformat()} for row in rows]


def collect_counterfactual_grading(
    store: Any,
    *,
    event_time: Any,
    closes: Sequence[float],
    symbol_underlying: str,
    now_iso: str,
    decision_id_for_bar: Callable[[str], str],
    carrier_decision_id: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[tuple[str, dict[str, Any]]]]:
    """Rows for every recorded decision that becomes gradable on this bar.

    Earlier decisions are looked up by the ids their bars deterministically
    produced (one per earlier trading session inside the snapshot window), so
    no new index or store is needed.  Returns ``(rows, diagnostics, to_mark)``:
    ``diagnostics`` lists pending/not-gradable reasons for telemetry and
    ``to_mark`` the terminal ``done`` records the caller writes once the
    carrying signal is durably enqueued.  ``not_gradable`` terminal records
    are written here (nothing is emitted for them).
    """
    getter = getattr(store, "get_decision_record", None)
    putter = getattr(store, "put_decision_record", None)
    if not callable(getter) or not callable(putter):
        return [], [], []
    bar_day = _bar_date(event_time)
    clean_closes = [float(c) for c in closes]
    if (
        bar_day is None
        or not clean_closes
        or any(not math.isfinite(c) or c <= 0 for c in clean_closes)
    ):
        return [], [], []
    from services.execution.lean_runtime.instrument_candidates import previous_trading_day

    normalized_root = os.getenv(SSF_NORMALIZED_ROOT_ENV) or None
    rows: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    to_mark: list[tuple[str, dict[str, Any]]] = []
    earlier = bar_day
    for _ in range(len(clean_closes)):
        earlier = previous_trading_day(earlier)
        decision_id = decision_id_for_bar(earlier.isoformat())
        if getter(_grading_record_id(decision_id)) is not None:
            continue
        stored = getter(decision_id)
        if not isinstance(stored, Mapping):
            continue
        # Rows parked on an earlier decision are graded once: they are collected again only if
        # that decision was dropped, expired or superseded without releasing them.
        if _carried_by_parked_decision(
            store, decision_id, bar_day=bar_day, grading_day=earlier,
            carrier_decision_id=carrier_decision_id,
        ):
            continue
        try:
            status, reason, decision_rows = _grade_one_decision(
                decision_id,
                stored,
                bar_day=bar_day,
                closes=clean_closes,
                symbol_underlying=symbol_underlying,
                now_iso=now_iso,
                normalized_root=normalized_root,
            )
        except Exception as exc:  # noqa: BLE001 - grading never blocks signal production
            log.warning("counterfactual grading failed for %s: %s", decision_id, exc)
            status, reason, decision_rows = GRADING_PENDING, f"grading_error: {type(exc).__name__}: {exc}", []
        state = {
            "status": status,
            "reason": reason,
            "graded_on_bar": bar_day.isoformat(),
            "recorded_at": now_iso,
        }
        diagnostics.append({"decision_id": decision_id, **state})
        if status == GRADING_DONE:
            rows.extend(decision_rows)
            to_mark.append((decision_id, state))
        elif status == GRADING_NOT_GRADABLE:
            putter(_grading_record_id(decision_id), state)
        else:
            putter(_grading_attempt_id(decision_id, bar_day), state)
    return rows, diagnostics, to_mark


def reconciled_intraday_bar_reader(
    symbol: str, session_date: str, bar_frequency: str, now: datetime
) -> Sequence[Any]:
    """Reconciled-only bars of one session; missing/quarantined/unreconciled days -> [].

    Built on ``intraday_bars.load_bars`` over the governed ``IntradayStore``; an
    unconfigured store raises (the decision stays pending, it is not expired by a
    deployment fault).
    """
    from services.research.intraday_bars import InsufficientCleanHistory, load_bars
    from services.source_ingestion.intraday_store import IntradayStore

    from services.execution.lean_runtime.instrument_candidates import normalize_underlying_code

    store = IntradayStore.from_env()
    # The store is keyed by the native code (2330); the execution identity (2330.TW) is
    # normalised for the read and restored on every returned bar.
    native = normalize_underlying_code(symbol)
    try:
        bars = load_bars(store, native, [session_date], bar_frequency, decision_time=now)
    except InsufficientCleanHistory:
        return []
    return [{**bar.to_dict(), "symbol": symbol} for bar in bars]


def official_daily_open_reader(symbol: str, session_date: str, now: datetime) -> Sequence[Any]:
    """The official daily bar (with its open) of one session from Source's stored snapshot.

    Only an official point that states its open is returned; a missing session, a missing open
    or a provisional collector close yields ``[]`` (the decision stays pending, then expires).
    A transport fault raises so the decision stays pending instead of expiring.
    """
    import urllib.error
    import urllib.parse
    import urllib.request

    from services.execution.lean_runtime.instrument_candidates import session_bounds

    base = (
        os.getenv("PANTHEON_SOURCE_INGEST_URL") or os.getenv("PANTHEON_SOURCE_INGEST_API_URL") or ""
    ).rstrip("/")
    if not base:
        raise RuntimeError("PANTHEON_SOURCE_INGEST_URL is required to read the next-session open")
    url = f"{base}/api/source-ingest/snapshots/latest?symbol={urllib.parse.quote(symbol, safe='')}"
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET"), timeout=5
        ) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return []
        raise
    if not isinstance(payload, Mapping):
        return []
    opens = payload.get("opens")
    if not isinstance(opens, Sequence) or isinstance(opens, (str, bytes)):
        return []
    for entry in opens:
        if not isinstance(entry, Mapping):
            continue
        stamp = parse_ts(entry.get("event_time"), field="event_time")
        if stamp.astimezone(TAIPEI_TZ).date().isoformat() != session_date:
            continue
        opened, _ = session_bounds(date.fromisoformat(session_date))
        return [{
            "symbol": symbol,
            "bar_start": opened.isoformat(),
            "bar_frequency": DAILY_FREQUENCY,
            "bar_availability_ts": payload.get("observed_at"),
            "open": entry.get("open"),
        }]
    return []


def _decision_bar_open(features: Any) -> Any:
    """The decision session's own open from the feature map (scalar or the series' last element)."""
    value = features.get("open") if isinstance(features, Mapping) else None
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        value = value[-1] if value else None
    return value


class PaperSignalProducer:
    """Generate signals for paper bindings and enqueue them onto their queues.

    Drains or ticks across all eligible paper bindings, setting up isolated Redis
    keys and validation per binding.
    """

    def __init__(
        self,
        store_for: Callable[[Any], Any],
        strategy: Any,
        intraday_bar_reader: Callable[[str, str, str, datetime], Sequence[Any]] | None = None,
        daily_bar_reader: Callable[[str, str, datetime], Sequence[Any]] | None = None,
        telemetry_for: Callable[[Mapping[str, Any]], Any] | None = None,
        corporate_action_reader: Callable[..., Mapping[str, Any]] | None = None,
        corporate_action_root: str | os.PathLike[str] | None = None,
    ) -> None:
        self._store_for = store_for
        self._strategy = strategy
        self._degraded_by_binding: dict[str, str] = {}
        self._reported_failures: dict[str, set[str]] = {}
        self._observed_failures: dict[str, set[str]] = {}
        self.unfinished_bindings: set[str] = set()
        self.settlement_waits: list[dict[str, str]] = []
        # (symbol, session_date, bar_frequency, now) -> reconciled-only bars of that session.
        self._intraday_bar_reader = intraday_bar_reader or reconciled_intraday_bar_reader
        # (symbol, session_date, now) -> the official daily bar of that session (with its open).
        self._daily_bar_reader = daily_bar_reader or official_daily_open_reader
        self._telemetry_for = telemetry_for or _decision_telemetry
        self._corporate_action_reader = corporate_action_reader
        self._corporate_action_root = corporate_action_root
        self._tick_corporate_action_data: dict[str, Any] | None = None

    def _corporate_action_store_available(self) -> bool:
        if self._corporate_action_reader is not None:
            return True
        from services.execution.lean_runtime.paper_runtime import (
            resolve_corporate_action_store_root,
        )
        from services.source_ingestion.corporate_action_reader import _path as _ca_db_path

        root = resolve_corporate_action_store_root(self._corporate_action_root)
        return _ca_db_path(root).is_file()

    def _query_corporate_actions_for_pending(
        self, pending_records: Sequence[Mapping[str, Any]], now: datetime
    ) -> dict[str, Any]:
        """Query governed ``tw_corporate_action`` once for parked Taiwan symbols only."""
        if not pending_records or not self._corporate_action_store_available():
            return {"actions": [], "halt_windows": []}
        from services.execution.lean_runtime.paper_runtime import (
            read_governed_corporate_actions,
            taiwan_corporate_action_symbol,
        )
        from services.source_ingestion.corporate_action_reader import (
            CorporateActionUnavailable,
            MAX_SPAN_DAYS,
        )

        symbols: set[str] = set()
        start_dates: list[date] = []
        end_dates: list[date] = []
        for rec in pending_records:
            if not isinstance(rec, Mapping):
                continue
            mapped = taiwan_corporate_action_symbol(rec.get("symbol"))
            if not mapped:
                continue
            plan = rec.get("plan")
            if not isinstance(plan, Mapping):
                continue
            try:
                d_day = date.fromisoformat(str(plan.get("decision_day") or "")[:10])
                t_day = date.fromisoformat(str(plan.get("target_day") or "")[:10])
            except ValueError:
                continue
            symbols.add(mapped)
            start_dates.append(d_day)
            end_dates.append(t_day)
        if not symbols or not start_dates or not end_dates:
            return {"actions": [], "halt_windows": []}
        start_day = min(start_dates)
        end_day = max(end_dates)
        if end_day < start_day:
            start_day = end_day
        if (end_day - start_day).days > MAX_SPAN_DAYS:
            start_day = end_day - timedelta(days=MAX_SPAN_DAYS)
        as_of_iso = now.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        try:
            return read_governed_corporate_actions(
                sorted(symbols),
                start_day.isoformat(),
                end_day.isoformat(),
                root=self._corporate_action_root,
                as_of=as_of_iso,
                reader=self._corporate_action_reader,
            )
        except CorporateActionUnavailable as exc:
            log.warning("corporate action reader unavailable for parked decisions: %s", exc)
            return {"actions": [], "halt_windows": []}

    @staticmethod
    def _evaluate_parked_corporate_action(
        pending: Mapping[str, Any], ca_data: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Determine whether a parked decision hits an official halt window or needs factor conversion."""
        from services.execution.lean_runtime.paper_runtime import (
            compute_corporate_action_quantity,
            symbol_matches_corporate_action,
            validate_corporate_action_row,
        )

        symbol = str(pending.get("symbol") or "")
        plan = pending.get("plan") or {}
        decision_day = str(plan.get("decision_day") or "")[:10]
        target_day = str(plan.get("target_day") or "")[:10]
        if not symbol or not decision_day or not target_day:
            return {"outcome": "none"}

        # Check official halt windows [halt_start, resume_date).
        halt_candidates: list[Mapping[str, Any]] = list(ca_data.get("halt_windows") or [])
        for act in ca_data.get("actions") or []:
            if isinstance(act, Mapping) and act.get("halt_start") and act.get("resume_date"):
                halt_candidates.append(act)
        for hw in halt_candidates:
            if not isinstance(hw, Mapping):
                continue
            if not symbol_matches_corporate_action(symbol, hw):
                continue
            h_start = str(hw.get("halt_start") or "")[:10]
            r_date = str(hw.get("resume_date") or "")[:10]
            if h_start and r_date and h_start <= target_day < r_date:
                return {
                    "outcome": "halt",
                    "halt_window": {
                        "action_id": hw.get("action_id"),
                        "symbol": hw.get("symbol"),
                        "venue": hw.get("venue"),
                        "halt_start": h_start,
                        "resume_date": r_date,
                    },
                }

        # Find corporate actions effective strictly after decision_day and on/before target_day.
        matching = sorted(
            [
                act
                for act in (ca_data.get("actions") or [])
                if isinstance(act, Mapping)
                and symbol_matches_corporate_action(symbol, act)
                and str(act.get("action_type") or "").strip() != "cash_dividend"
                and decision_day < str(act.get("effective_date") or "")[:10] <= target_day
            ],
            key=lambda row: (str(row.get("effective_date") or ""), str(row.get("action_id") or "")),
        )
        if not matching:
            return {"outcome": "none"}

        decision_out = pending.get("decision_out") if isinstance(pending.get("decision_out"), Mapping) else {}
        out_meta = decision_out.get("metadata") if isinstance(decision_out.get("metadata"), Mapping) else {}
        kind = str(out_meta.get("kind") or "").strip()
        inst_id = str(out_meta.get("instrument_id") or "").strip()
        if (kind and kind != "cash_share") or inst_id.startswith("ssf:"):
            return {
                "outcome": "refuse_non_cash_share",
                "reason": "corporate_action_non_cash_share_unsupported",
                "actions": [str(a.get("action_id") or "") for a in matching],
            }

        raw_qty = decision_out.get("quantity")
        if isinstance(raw_qty, bool) or not isinstance(raw_qty, (int, float)) or not math.isfinite(float(raw_qty)):
            return {"outcome": "none"}
        from fractions import Fraction

        orig_qty = float(raw_qty)
        qty = orig_qty
        cum_qf_frac = Fraction(1, 1)
        cum_pf = 1.0
        applied_events: list[dict[str, Any]] = []
        for act in matching:
            validated, err_reason = validate_corporate_action_row(act)
            if validated is None:
                if err_reason == "cash_dividend_not_adjusted":
                    continue
                return {
                    "outcome": "refuse_invalid",
                    "reason": err_reason or "corporate_action_invalid_identity",
                    "action_id": str(act.get("action_id") or ""),
                }
            _exact, qty, _rem = compute_corporate_action_quantity(
                qty,
                validated["quantity_factor"],
                numerator=validated.get("quantity_factor_numerator"),
                denominator=validated.get("quantity_factor_denominator"),
            )
            act_ratio = Fraction(
                int(validated["quantity_factor_numerator"]),
                int(validated["quantity_factor_denominator"]),
            )
            cum_qf_frac *= act_ratio
            cum_pf *= validated["price_factor"]
            applied_events.append(
                {
                    "action_id": validated["action_id"],
                    "action_type": validated["action_type"],
                    "effective_date": validated["effective_date"],
                    "quantity_factor": validated["quantity_factor"],
                    "quantity_factor_numerator": validated["quantity_factor_numerator"],
                    "quantity_factor_denominator": validated["quantity_factor_denominator"],
                    "price_factor": validated["price_factor"],
                    "reference_price": validated["reference_price"],
                }
            )
        if not applied_events:
            return {"outcome": "none"}
        converted_qty: int | float = int(qty) if float(qty).is_integer() else float(qty)
        original_qty_out: int | float = int(orig_qty) if float(orig_qty).is_integer() else float(orig_qty)
        return {
            "outcome": "convert",
            "original_quantity": original_qty_out,
            "converted_quantity": converted_qty,
            "quantity_factor": float(cum_qf_frac),
            "quantity_factor_numerator": int(cum_qf_frac.numerator),
            "quantity_factor_denominator": int(cum_qf_frac.denominator),
            "price_factor": cum_pf,
            "actions": applied_events,
        }

    def _set_binding_failure(self, binding_id: str, reason: str) -> None:
        self._degraded_by_binding[binding_id] = reason
        observed = self._observed_failures.setdefault(binding_id, set())
        if reason not in observed and reason not in self._reported_failures.get(binding_id, set()):
            log.warning("paper_signal_producer binding=%s reason=%s", binding_id, reason)
        observed.add(reason)
        # Retain the transition even if an outer deadline interrupts this tick.
        self._reported_failures.setdefault(binding_id, set()).add(reason)

    def _log_binding_recoveries(self) -> None:
        for bid in list(self._reported_failures):
            if bid not in self._degraded_by_binding:
                log.info("paper_signal_producer binding=%s failure cleared: %s",
                         bid, sorted(self._reported_failures[bid]))
        self._reported_failures = self._observed_failures

    @staticmethod
    def _lifecycle_binding(binding: Mapping[str, Any]) -> dict[str, Any]:
        """Freeze only lifecycle identity, never opaque binding configuration."""
        binding_metadata = binding.get("metadata") or {}
        snapshot = {key: value for key, value in binding.items() if key in {
            "binding_id", "runtime_id", "capital_pool_id", "artifact_id", "artifact_version",
            "plan_id", "deployment_plan_id", "persona_capital_binding_id", "persona_id",
            "sponsor_persona_id", "deployment_stage", "deployment_mode", "effective_at",
            "tenant_id", "environment",
        }}
        snapshot["metadata"] = {key: binding_metadata[key] for key in ("persona_id", "sponsor_persona_id") if key in binding_metadata}
        return snapshot

    def _decision_journey(
        self, store: Any, binding: Mapping[str, Any], pending: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """First writer owns identity and exact park payload; pending stays immutable."""
        decision_id = str(pending["decision_id"])
        existing = store.get_decision_record(decision_id + DECISION_JOURNEY_SUFFIX)
        if isinstance(existing, Mapping):
            return existing
        out = pending["decision_out"]
        out_metadata = out.get("metadata") or {}
        metadata = {key: out_metadata[key] for key in ("persona_id", "sponsor_persona_id") if key in out_metadata}
        plan = pending["plan"]
        parked_at = plan.get("decision_time") or out_metadata.get("decision_time") or out_metadata["market_input_event_time"]
        binding = self._lifecycle_binding(binding)
        signal = json.loads(json.dumps(out))
        # Deterministic fallback also preserves identity if the identity write fails.
        seed = str(uuid.uuid5(uuid.NAMESPACE_URL, "paper-decision:" + decision_id))
        envelope = mint_trade_envelope(
            {"tenant_id": out.get("tenant_id") or binding.get("tenant_id") or "default",
             "environment": "paper", **dict(out.get("correlation_envelope") or {})},
            producer="execution.paper-signal-producer", now=str(parked_at),
            event_id=str(uuid.uuid5(uuid.NAMESPACE_URL, decision_id + ":origin")),
            journey_id=out.get("journey_id") or "tj_" + seed,
            id_factory=lambda: seed,
        )
        signal["correlation_envelope"] = envelope
        signal["journey_id"] = envelope["journey_id"]
        _paper_signal_identity(signal, binding, str(parked_at))
        metadata.update({key: signal[key] for key in (
            "signal_id", "run_id", "journey_id", "correlation_envelope",
        )})
        metadata.update({
            "decision_id": decision_id, "strategy_id": out["strategy_id"],
            "quantity": out.get("quantity"), "side": str(out.get("action") or "").lower(),
            "symbol": pending["symbol"], "decision_status": STATUS_PENDING,
            "reason_code": STATUS_PENDING,
            "reason_detail": {key: plan[key] for key in ("decision_day", "target_day", "expires_at")},
            **{key: plan[key] for key in ("decision_day", "target_day", "expires_at", "execution_target_bar_start")},
            "sequence_no": 1, "causal_parent_id": envelope["event_id"],
        })
        record = {"journey_id": envelope["journey_id"], "correlation_envelope": envelope,
                  "parked_at": parked_at, "binding": dict(binding), "metadata": metadata}
        # Payload construction is independent of delivery availability.
        try:
            record["park_event"] = self._telemetry_for(binding).build_event(
                "trade_decision", {"action": "trade_decision_recorded"}, metadata=metadata,
                event_id=str(uuid.uuid5(uuid.NAMESPACE_URL, decision_id + ":" + STATUS_PENDING)),
                created_at=str(parked_at),
            )
        except Exception as exc:  # telemetry never governs settlement
            self._set_binding_failure(str(binding["binding_id"]), f"decision_lifecycle_unavailable: {exc}")
        try:
            return store.put_decision_record(decision_id + DECISION_JOURNEY_SUFFIX, record)
        except Exception as exc:
            self._set_binding_failure(str(binding["binding_id"]), f"decision_journey_write_failed: {exc}")
            return record

    def _emit_decision_state(
        self, store: Any, decision_id: str, journey: Mapping[str, Any],
        settled: Mapping[str, Any] | None = None,
    ) -> None:
        """Retry exact events on every index pass; mark only remote acceptance."""
        binding_id = str(journey["binding"]["binding_id"])
        state = STATUS_EXPIRED if settled is not None else STATUS_PENDING
        marker = decision_id + DECISION_SENT_SUFFIX + state
        try:
            if store.get_decision_record(marker) is not None:
                return
            release_binding = settled.get("release_binding") if settled is not None else None
            emitter = self._telemetry_for(release_binding or journey["binding"])
            if getattr(emitter, "enabled", True) is False:
                return  # optional telemetry is unconfigured; leave no sent marker
            payload = self._park_event(journey)
            if not isinstance(payload, Mapping):
                raise ValueError("park lifecycle payload unavailable")
            if settled is None:
                terminal = store.get_decision_record(decision_id + SETTLEMENT_RECORD_SUFFIX)
                if isinstance(terminal, Mapping) and terminal.get("reason") == "superseded_by_publication":
                    retired_at = terminal.get("retired_at")
                    created_at = payload.get("created_at")
                    # TEL-001 E-4 compares timestamp strings. A +08:00 park
                    # before retirement can therefore be rejected as too late.
                    # Correct only this provably rejected representation, keeping
                    # the same instant, event identity and frozen store records.
                    if created_at and retired_at and created_at > retired_at:
                        instant = parse_ts(created_at)
                        canonical = instant.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                        if instant <= parse_ts(retired_at) and canonical <= retired_at:
                            payload = {**payload, "created_at": canonical}
            if settled is not None:
                # Derive expiry from the frozen park payload so a redeploy cannot
                # change binding/authority fields on a retry of the same event id.
                payload = json.loads(json.dumps(payload))
                metadata = payload["metadata"]
                metadata.update({
                    "decision_status": STATUS_EXPIRED,
                    "reason_code": settled.get("reason", "target_session_not_reconciled_by_expiry"),
                    "reason_detail": {
                        **metadata["reason_detail"], "expired_at": settled["expired_at"],
                        **{key: settled[key] for key in (
                            "retired_at", "retired_binding_id", "replacement_binding_id", "target_day",
                        ) if key in settled},
                    },
                    "sequence_no": 2, "causal_parent_id": payload["event_id"],
                    "correlation_envelope": payload["correlation_envelope"],
                })
                event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, decision_id + ":" + state))
                payload.update({
                    "event_id": event_id, "created_at": str(settled["expired_at"]),
                    "sequence_no": 2, "causal_parent_id": metadata["causal_parent_id"],
                    "correlation_envelope": propagate_envelope(
                        payload["correlation_envelope"], producer="execution.paper_runtime",
                        event_id=event_id, event_time=str(settled["expired_at"]),
                    ),
                })
                if release_binding:
                    # Expiry is observed after retirement. Keep the park/parent identity,
                    # but emit under the active binding, whose lifetime includes this clock.
                    metadata["decision_origin"] = {
                        "binding_id": binding_id,
                        "artifact_version": journey["binding"].get("artifact_version"),
                    }
                    payload = emitter.build_event(
                        "trade_decision", {"action": "trade_decision_recorded"}, metadata=metadata,
                        event_id=event_id, created_at=str(settled["expired_at"]),
                    )
            if payload is None or not emitter.emit_payload(payload):
                raise ValueError("telemetry did not accept " + state)
            receipt = {"event_id": payload["event_id"]}
            if settled is not None:
                receipt.update(reason_code=(payload.get("metadata") or {}).get("reason_code"),
                               target_day=(payload.get("metadata") or {}).get("target_day"))
            store.put_decision_record(marker, receipt)
        except Exception as exc:
            self._set_binding_failure(binding_id, f"decision_lifecycle_unavailable: {exc}")

    def _park_event(self, journey: Mapping[str, Any]) -> Mapping[str, Any] | None:
        payload = journey.get("park_event")
        if isinstance(payload, Mapping):
            return payload
        # A failed build did not send anything. Retry from the frozen inputs,
        # never from the current binding or the current settlement clock.
        decision_id = journey["metadata"]["decision_id"]
        return self._telemetry_for(journey["binding"]).build_event(
            "trade_decision", {"action": "trade_decision_recorded"}, metadata=dict(journey["metadata"]),
            event_id=str(uuid.uuid5(uuid.NAMESPACE_URL, decision_id + ":" + STATUS_PENDING)),
            created_at=str(journey["parked_at"]),
        )

    @property
    def degraded_bindings(self) -> dict[str, str]:
        """Return binding-scoped reasons that prevented the latest tick."""

        return dict(self._degraded_by_binding)

    def _park_pending_intraday(
        self,
        store: Any,
        binding_id: str,
        decision_id: str,
        pending: Mapping[str, Any],
        out: Mapping[str, Any],
        grading_marks: Sequence[tuple[str, Mapping[str, Any]]] = (),
        lifecycle_binding: Mapping[str, Any] | None = None,
    ) -> int:
        putter = getattr(store, "put_decision_record", None)
        getter = getattr(store, "get_decision_record", None)
        if not callable(putter) or not callable(getter) or not decision_id:
            self._set_binding_failure(binding_id, "intraday_settlement_store_unsupported")
            return 0
        if isinstance(out.get("expression"), Mapping):
            self._set_binding_failure(binding_id, "intraday_expression_unsupported")
            return 0
        try:
            record = {**dict(pending), "binding_id": binding_id, "decision_out": json.loads(json.dumps(out))}
            if grading_marks:
                # Counterfactual rows ride in decision_out; they are marked graded only once the
                # carrying order is really released, exactly as the immediate path marks on enqueue.
                record["grading_marks"] = json.loads(json.dumps([[gid, dict(state)] for gid, state in grading_marks]))
        except (TypeError, ValueError):
            self._set_binding_failure(binding_id, "intraday_decision_not_serialisable")
            return 0
        # Index first, pending second: an interruption between the two leaves a discoverable
        # index entry with no pending record (settlement skips it), never an undiscoverable
        # pending record.  Both steps are idempotent so a restart/retry completes them, and a
        # retry after the submission cutoff (which never reaches here) cannot strand a record.
        existing_pending = getter(decision_id + PENDING_RECORD_SUFFIX)
        journey = self._decision_journey(
            store, lifecycle_binding or {**dict(out), "binding_id": binding_id},
            existing_pending if isinstance(existing_pending, Mapping) else record,
        )
        day = str((existing_pending if isinstance(existing_pending, Mapping) else pending)["plan"]["decision_day"])
        slot = 0
        while True:
            existing = getter(index_slot_id(binding_id, day, slot))
            if existing is None:
                putter(index_slot_id(binding_id, day, slot), {"decision_id": decision_id})
                break
            if existing.get("decision_id") == decision_id:
                break
            slot += 1
        if existing_pending is None:
            # Carry first, pending second: a carry without a pending record holds nothing.
            bar_day = _bar_date((out.get("metadata") or {}).get("market_input_event_time"))
            for graded_id, _state in grading_marks:
                if bar_day is not None:
                    putter(_grading_carry_id(graded_id, bar_day), {"carrier_decision_id": decision_id})
            putter(decision_id + PENDING_RECORD_SUFFIX, record)
        self._emit_decision_state(store, decision_id, journey)
        log.info("intraday decision %s parked as pending_settlement for %s", decision_id, binding_id)
        return 0

    def _pending_ids(self, binding, now, store=None):
        store = store if store is not None else self._store_for(binding)
        today = now.astimezone(TAIPEI_TZ).date()
        for back in range(PENDING_DISCOVERY_DAYS):
            day = (today - timedelta(days=back)).isoformat()
            slot = 0
            while True:
                entry = store.get_decision_record(index_slot_id(binding["binding_id"], day, slot))
                if entry is None:
                    break
                slot += 1
                yield str(entry["decision_id"])

    def _supersede_one(self, store, binding, decision_id):
        settled = supersede_pending_decision(
            store, decision_id, binding_id=binding["binding_id"],
            retired_at=binding["retired_at"],
            replacement_binding_id=binding.get("replacement_binding_id"),
        )
        if not isinstance(settled, Mapping) or settled.get("reason") != "superseded_by_publication":
            return
        pending = store.get_decision_record(decision_id + PENDING_RECORD_SUFFIX)
        if isinstance(pending, Mapping) and isinstance(pending.get("decision_out"), Mapping):
            journey = self._decision_journey(store, binding, pending)
            self._emit_decision_state(store, decision_id, journey)
            self._emit_decision_state(store, decision_id, journey, settled)

    def supersede_retired_pending(self, binding: Mapping[str, Any], now_iso: str) -> int:
        """Fallback when no verified shared-runtime successor is available."""
        now = parse_ts(now_iso, field="now")
        if _is_trader_servant_paper_book_binding(binding) or not _recently_retired_paper_binding(binding, now):
            return 0
        store = self._store_for(binding)
        for decision_id in self._pending_ids(binding, now, store):
            self._supersede_one(store, binding, decision_id)
        return 0

    def settle_pending_intraday(self, binding: Any, now_iso: str, *,
                                replacement_binding=None, decision_ids=None) -> int:
        """Advance parked intraday decisions; enqueue only those whose fill is real.

        Reads the per-binding pending index, asks the reconciled-only reader for the D+1
        bars, writes the immutable settlement/grade records through ``advance_decision``
        and only then releases a settled decision into the ordinary execution queue with
        the real first-bar open.  Expired (missing/quarantined/late data) decisions are
        closed ``expired_no_price`` and never enqueued.
        """
        b_dict = _binding_dict_from_obj(binding)
        binding_id = b_dict["binding_id"]
        if _is_trader_servant_paper_book_binding(binding):
            self._degraded_by_binding.pop(binding_id, None)
            return 0
        retired = b_dict.get("status") == "retired"
        if retired and replacement_binding is None:
            return self.supersede_retired_pending(b_dict, now_iso)
        if retired and not _recently_retired_paper_binding(b_dict, parse_ts(now_iso)):
            return 0
        store = self._store_for(binding)
        getter = getattr(store, "get_decision_record", None)
        if not callable(getter) or not callable(getattr(store, "put_decision_record", None)):
            return 0
        now = parse_ts(now_iso, field="now")
        released = 0
        destination_dict = _binding_dict_from_obj(replacement_binding or binding)
        if destination_dict.get("status") == "paused":
            self._hold_paused(b_dict, destination_dict, now, store, decision_ids)
            return 0
        operator_window = (destination_dict.get("metadata") or {}).get("operator_pause_window")

        def reader(symbol: str, session_date: str, frequency: str) -> Sequence[Any]:
            if frequency == DAILY_FREQUENCY:
                return self._daily_bar_reader(symbol, session_date, now)
            return self._intraday_bar_reader(symbol, session_date, frequency, now)

        # Discover every outstanding decision over the whole record-retention window (not a
        # calendar-age guess): a decision whose D+1 is after a long holiday stays discoverable
        # until settlement/grading is terminal or the store itself retires the record.
        candidate_ids = list(decision_ids if decision_ids is not None else self._pending_ids(b_dict, now))
        if self._tick_corporate_action_data is not None:
            ca_data = self._tick_corporate_action_data
        else:
            unsettled_pending = []
            for did in candidate_ids:
                if getter(did + ENQUEUED_RECORD_SUFFIX) is not None:
                    continue
                if getter(did + SETTLEMENT_RECORD_SUFFIX) is not None:
                    continue
                rec = getter(did + PENDING_RECORD_SUFFIX)
                if isinstance(rec, Mapping):
                    unsettled_pending.append(rec)
            ca_data = self._query_corporate_actions_for_pending(unsettled_pending, now)

        for decision_id in candidate_ids:
            already_enqueued = getter(decision_id + ENQUEUED_RECORD_SUFFIX) is not None
            pending = getter(decision_id + PENDING_RECORD_SUFFIX)
            if retired and (not isinstance(pending, Mapping) or
                    parse_ts(pending["plan"]["execution_target_bar_start"]) >= parse_ts(b_dict["retired_at"])):
                self._supersede_one(store, b_dict, decision_id)
                continue
            existing = getter(decision_id + SETTLEMENT_RECORD_SUFFIX)
            if retired and existing is not None and existing.get("retired_binding_id") != binding_id:
                continue  # pre-cutover terminal records are immutable and never newly released
            journey = None
            # Legacy already-admitted orders have their own runtime journey.
            # Do not open another one while revisiting their grading index.
            should_observe = not already_enqueued or getter(decision_id + DECISION_JOURNEY_SUFFIX) is not None
            if should_observe and isinstance(pending, Mapping) and isinstance(pending.get("decision_out"), Mapping):
                journey = self._decision_journey(store, b_dict, pending)
                self._emit_decision_state(store, decision_id, journey)
            context: dict[str, Any] = (
                {
                    "retired_binding_id": binding_id,
                    "retired_at": b_dict["retired_at"],
                    "replacement_binding_id": replacement_binding["binding_id"],
                    "target_open_before_retirement": True,
                    "release_binding": self._lifecycle_binding(replacement_binding),
                }
                if retired
                else {}
            )
            ca_eval: dict[str, Any] = {"outcome": "none"}
            if existing is None and isinstance(pending, Mapping) and (ca_data.get("actions") or ca_data.get("halt_windows")):
                ca_eval = self._evaluate_parked_corporate_action(pending, ca_data)
                if ca_eval["outcome"] == "halt":
                    settled = store.put_decision_record(
                        decision_id + SETTLEMENT_RECORD_SUFFIX,
                        {
                            **pending,
                            "status": STATUS_EXPIRED,
                            "fill": None,
                            "reason": "corporate_action_halt",
                            "expired_at": now.astimezone(TAIPEI_TZ).isoformat(),
                            "target_day": pending["plan"]["target_day"],
                            "corporate_action_halt": ca_eval["halt_window"],
                            **context,
                        },
                    )
                    if journey:
                        self._emit_decision_state(store, decision_id, journey, settled)
                    continue
                if ca_eval["outcome"] == "refuse_non_cash_share":
                    settled = store.put_decision_record(
                        decision_id + SETTLEMENT_RECORD_SUFFIX,
                        {
                            **pending,
                            "status": STATUS_EXPIRED,
                            "fill": None,
                            "reason": ca_eval["reason"],
                            "expired_at": now.astimezone(TAIPEI_TZ).isoformat(),
                            "target_day": pending["plan"]["target_day"],
                            "corporate_action_refusal": {
                                "reason": ca_eval["reason"],
                                "actions": ca_eval["actions"],
                                "detail": "Only cash_share positions are adjusted; TAIFEX adjusted contracts are out of scope",
                            },
                            **context,
                        },
                    )
                    if journey:
                        self._emit_decision_state(store, decision_id, journey, settled)
                    continue
                if ca_eval["outcome"] == "refuse_invalid":
                    self._set_binding_failure(binding_id, str(ca_eval["reason"]))
                    continue
                if ca_eval["outcome"] == "convert":
                    adjustment_payload = {
                        "original_quantity": ca_eval["original_quantity"],
                        "converted_quantity": ca_eval["converted_quantity"],
                        "quantity_factor": ca_eval["quantity_factor"],
                        "price_factor": ca_eval["price_factor"],
                        "actions": ca_eval["actions"],
                    }
                    if ca_eval["converted_quantity"] == 0:
                        settled = store.put_decision_record(
                            decision_id + SETTLEMENT_RECORD_SUFFIX,
                            {
                                **pending,
                                "status": STATUS_EXPIRED,
                                "fill": None,
                                "reason": "corporate_action_converted_to_zero",
                                "expired_at": now.astimezone(TAIPEI_TZ).isoformat(),
                                "target_day": pending["plan"]["target_day"],
                                "original_quantity": ca_eval["original_quantity"],
                                "converted_quantity": 0,
                                "corporate_action_adjustment": adjustment_payload,
                                **context,
                            },
                        )
                        if journey:
                            self._emit_decision_state(store, decision_id, journey, settled)
                        continue
                    context.update(
                        original_quantity=ca_eval["original_quantity"],
                        converted_quantity=ca_eval["converted_quantity"],
                        corporate_action_adjustment=adjustment_payload,
                    )
            try:
                advance_decision(store, decision_id, reader, now=now,
                                 settlement_context=context or None,
                                 operator_pause_window=operator_window)
            except Exception as exc:  # noqa: BLE001 - a reader fault leaves the decision pending
                self._set_binding_failure(binding_id, f"intraday_settlement_unavailable: {exc}")
                continue
            if already_enqueued:
                # Order already admitted; advance_decision above still graded it (deferred grading).
                continue
            settled = getter(decision_id + SETTLEMENT_RECORD_SUFFIX)
            if isinstance(settled, Mapping) and settled.get("status") == STATUS_EXPIRED and journey:
                self._emit_decision_state(store, decision_id, journey, settled)
            if not isinstance(settled, Mapping) or settled.get("status") != STATUS_SETTLED:
                continue
            pending = getter(decision_id + PENDING_RECORD_SUFFIX) or {}
            decision_out = pending.get("decision_out")
            if not isinstance(decision_out, Mapping):
                continue
            release_out = json.loads(json.dumps(decision_out))
            ca_adjustment = settled.get("corporate_action_adjustment")
            if isinstance(ca_adjustment, Mapping) and "converted_quantity" in ca_adjustment:
                converted_qty = ca_adjustment["converted_quantity"]
                release_out["quantity"] = converted_qty
                release_meta = release_out.setdefault("metadata", {})
                release_meta["original_quantity"] = ca_adjustment.get("original_quantity")
                release_meta["converted_quantity"] = converted_qty
                release_meta["corporate_action_adjustment"] = json.loads(json.dumps(ca_adjustment))
                if "units" in release_meta:
                    release_meta["units"] = converted_qty
                if isinstance(release_meta.get("expression_decision"), dict) and "units" in release_meta["expression_decision"]:
                    release_meta["expression_decision"]["units"] = converted_qty
            if journey:
                release_out["journey_id"] = journey["journey_id"]
                release_out["correlation_envelope"] = journey["correlation_envelope"]
                release_out.setdefault("metadata", {})["journey_id"] = journey["journey_id"]
                try:
                    park_event = self._park_event(journey)
                    if park_event:
                        release_out["metadata"]["parked_decision_event"] = park_event
                except Exception as exc:
                    self._set_binding_failure(binding_id, f"decision_lifecycle_unavailable: {exc}")
            self._drop_already_graded_rows(store, release_out)
            destination = replacement_binding or binding
            if retired or (operator_window and operator_window.get("resumed_at") and
                           parse_ts(pending["plan"]["execution_target_bar_start"]) < parse_ts(operator_window["resumed_at"])):
                metadata = release_out.setdefault("metadata", {})
                metadata["decision_origin"] = {
                    "binding_id": binding_id,
                    "artifact_id": b_dict.get("artifact_id"),
                    "artifact_version": b_dict.get("artifact_version"),
                    "artifact_checksum": metadata.get("artifact_checksum"),
                    "retired_at": b_dict.get("retired_at"),
                    "decision_time": release_out.get("timestamp"),
                    "replacement_binding_id": destination["binding_id"],
                }
                # Execution happens now under the successor. The decision clock stays
                # in the frozen pending/journey and origin; do not trip the 24h admission guard.
                release_out["timestamp"] = now_iso
                release_out["binding_id"] = destination["binding_id"]
                metadata["binding_id"] = destination["binding_id"]
            count = self._enqueue_output(
                destination, now_iso, release_out, settled_fill=settled["fill"]
            )
            if count:
                for graded_id, graded_state in pending.get("grading_marks") or ():
                    store.put_decision_record(
                        _grading_record_id(graded_id),
                        {**graded_state, "carried_by_signal_id": decision_out.get("signal_id")},
                    )
            # Marked even when dedup skipped the enqueue: the order is already admitted.
            store.put_decision_record(
                decision_id + ENQUEUED_RECORD_SUFFIX,
                {"decision_id": decision_id, "enqueued": count,
                 "released_to_binding_id": _binding_dict_from_obj(destination)["binding_id"],
                 "released_at": now_iso,
                 "decision_origin": (release_out.get("metadata") or {}).get("decision_origin")}
            )
            released += count
        return released

    @staticmethod
    def _drop_already_graded_rows(store: Any, out: dict[str, Any]) -> None:
        """Strip counterfactual rows another signal already carried (rows parked before the carry fix)."""
        metadata = out.get("metadata")
        rows = metadata.get(COUNTERFACTUAL_ROWS_KEY) if isinstance(metadata, dict) else None
        if not isinstance(rows, list):
            return
        kept = []
        for row in rows:
            done = store.get_decision_record(_grading_record_id(str(row.get("decision_id") or ""))) \
                if isinstance(row, Mapping) else None
            carried_by = done.get("carried_by_signal_id") if isinstance(done, Mapping) else None
            if carried_by and carried_by != out.get("signal_id"):
                continue
            kept.append(row)
        if kept:
            metadata[COUNTERFACTUAL_ROWS_KEY] = kept
        else:
            metadata.pop(COUNTERFACTUAL_ROWS_KEY, None)

    def produce(self, binding: Any, now_iso: str) -> int:
        """Emit + enqueue signals for one binding; return the count enqueued."""
        b_dict = _binding_dict_from_obj(binding)
        binding_id = b_dict["binding_id"]
        self._degraded_by_binding.pop(binding_id, None)
        if _is_trader_servant_paper_book_binding(binding):
            return 0
        if b_dict.get("status") == "paused":
            self._hold_paused(b_dict, b_dict, parse_ts(now_iso), self._store_for(binding))
            return 0
        if b_dict.get("status") == "retired":
            return self.supersede_retired_pending(b_dict, now_iso)
        try:
            released = self.settle_pending_intraday(binding, now_iso)
        except Exception as exc:  # noqa: BLE001 - a settlement-index fault must not block daily production
            self._set_binding_failure(binding_id, f"intraday_settlement_unavailable: {exc}")
            released = 0
        return released + self._produce_current(binding, binding_id, now_iso)

    def _produce_current(self, binding: Any, binding_id: str, now_iso: str) -> int:
        if _binding_dict_from_obj(binding).get("status") == "paused":
            return 0
        if _is_trader_servant_paper_book_binding(binding):
            self._degraded_by_binding.pop(binding_id, None)
            return 0

        # Generate strategy output
        try:
            out = self._strategy(binding, now_iso)
        except SignalDecisionUnavailable as exc:
            self._set_binding_failure(binding_id, str(exc))
            return 0

        if isinstance(out, dict) and "portfolio_decisions" in out:
            return sum(self._enqueue_output(binding, now_iso, decision)
                       for decision in out["portfolio_decisions"])
        return self._enqueue_output(binding, now_iso, out)

    def _enqueue_output(
        self,
        binding: Any,
        now_iso: str,
        out: Any,
        *,
        settled_fill: Mapping[str, Any] | None = None,
    ) -> int:
        b_dict = _binding_dict_from_obj(binding)
        binding_id = b_dict["binding_id"]
        store = self._store_for(binding)

        enqueued = 0
        binding_metadata = b_dict.get("metadata") if isinstance(b_dict.get("metadata"), Mapping) else {}
        inline_book = (
            b_dict.get("persona_book")
            or binding_metadata.get("persona_book")
            or (
                binding_metadata.get("expression_inputs", {}).get("persona_book")
                if isinstance(binding_metadata.get("expression_inputs"), Mapping)
                else None
            )
        )
        if isinstance(out, list):
            # Legacy list-of-signals flow
            from services.execution.lean_runtime.futures_session_inputs import (
                attach_futures_session_inputs,
            )
            from services.execution.lean_runtime.signal_producer import is_signal_already_admitted
            for sig in out:
                if "metadata" not in sig:
                    sig["metadata"] = {}
                if isinstance(sig["metadata"], dict):
                    sig["metadata"]["is_real_order"] = False
                    sig["metadata"]["is_real_capital"] = False
                    sig_book = sig["metadata"].get("persona_book") or inline_book
                    if sig_book is not None and "session_settlement_prices" not in sig["metadata"]:
                        attach_futures_session_inputs(
                            sig,
                            sig_book,
                            trade_date=sig["metadata"].get("trade_date")
                            or str(sig.get("timestamp") or now_iso)[:10],
                        )
                _paper_signal_identity(sig, b_dict, now_iso)
                if is_signal_already_admitted(store, str(sig.get("signal_id") or "")):
                    continue
                store.enqueue(sig)
                enqueued += 1
        elif isinstance(out, dict):
            # First-class decision dict flow
            from services.execution.lean_runtime.futures_session_inputs import (
                attach_futures_session_inputs,
            )
            from services.execution.lean_runtime.signal_producer import (
                DecisionSignalProducer,
                is_signal_already_admitted,
            )
            dsp = DecisionSignalProducer(store)

            # A released daily decision was parked after its expression was resolved and applied,
            # so the missing expression is expected there and must not downgrade it to HOLD.
            if (
                settled_fill is None
                and (out.get("metadata") or {}).get("target_expression_required")
                and not out.get("expression")
            ):
                out["action"] = "HOLD"
                out["metadata"]["reason_code"] = "candidates_unavailable"
                out["metadata"]["detail"] = "target_position_v1 requires expression layer"
            for mid, snapshot in (out.get("metadata") or {}).get("member_candidate_pool_snapshots", {}).items():
                putter = getattr(store, "put_decision_record", None)
                if not callable(putter):
                    self._set_binding_failure(binding_id, "candidate_pool_store_unsupported")
                    return 0
                putter(f"candidate-pool-{binding_id}-{mid}-{snapshot['digest']}", snapshot)
            pool_snapshot = (out.get("metadata") or {}).get("candidate_pool_snapshot")
            if pool_snapshot is not None:
                putter = getattr(store, "put_decision_record", None)
                if not callable(putter):
                    self._set_binding_failure(binding_id, "candidate_pool_store_unsupported")
                    return 0
                # Store HOLD days as well as trades, before deduplication or
                # expression selection can return early.
                putter(f"candidate-pool-{binding_id}-{pool_snapshot['digest']}", pool_snapshot)

            # An explicit signal_id marks a decision whose identity is already
            # deterministic; reuse the store's processed or execution-fence record
            # instead of rebuilding and re-enqueueing an already-admitted decision.
            explicit_signal_id = str(out.get("signal_id") or "").strip()
            if explicit_signal_id and is_signal_already_admitted(store, explicit_signal_id):
                log.info(
                    "paper_signal_producer skipped completed decision %s for binding %s",
                    explicit_signal_id,
                    binding_id,
                )
                return 0

            intraday_pending = out.pop("intraday_settlement", None)
            daily_pending = None
            if (
                isinstance(intraday_pending, Mapping)
                and settled_fill is None
                and intraday_pending["plan"]["bar_frequency"] == DAILY_FREQUENCY
            ):
                # Daily: park only after the expression and grading inputs are resolved so the
                # parked decision carries them and is released unchanged at the next open.
                daily_pending, intraday_pending = intraday_pending, None
            if isinstance(intraday_pending, Mapping) and settled_fill is None:
                # Step 4: the decision is only a durable pending_settlement record.  It is
                # NOT enqueued: no order may reach the consumer before the D+1 first bar
                # is reconciled and the delayed settlement fills it (see
                # ``settle_pending_intraday``).
                return self._park_pending_intraday(
                    store, binding_id, str(out.get("decision_id") or ""), intraday_pending, out,
                    lifecycle_binding=b_dict,
                )

            expression = out.pop("expression", None)
            if isinstance(expression, Mapping):
                # The instrument decision is durable before any order exists. A
                # restart reuses the stored record instead of deciding again.
                decision_id = str(out.get("decision_id") or "")
                getter = getattr(store, "get_decision_record", None)
                putter = getattr(store, "put_decision_record", None)
                if not callable(getter) or not callable(putter):
                    self._set_binding_failure(binding_id,
                        "expression_store_unsupported: pending store cannot persist decisions"
                    )
                    return 0
                stored = getter(decision_id)
                expression_view = dict(expression["view"])
                if stored is None:
                    evaluated = expression["evaluate"]()
                    expression_view = dict(evaluated["view"])
                    stored = putter(
                        decision_id,
                        {
                            "record": dict(evaluated["decision"]),
                            "kind": expression_view.get("kind"),
                            "multiplier": expression_view.get("multiplier"),
                            "replay_input": evaluated.get("replay_input"),
                            **(
                                {"pre_trade_sizing": evaluated["pre_trade_sizing"]}
                                if isinstance(evaluated.get("pre_trade_sizing"), Mapping)
                                else {}
                            ),
                        },
                    )
                apply_expression_record(out, expression_view, stored)

            if "metadata" not in out:
                out["metadata"] = {}
            if isinstance(out["metadata"], dict):
                out["metadata"]["is_real_order"] = False
                out["metadata"]["is_real_capital"] = False
                out_book = out["metadata"].get("persona_book") or inline_book
                if out_book is not None and "session_settlement_prices" not in out["metadata"]:
                    attach_futures_session_inputs(
                        out,
                        out_book,
                        trade_date=out["metadata"].get("trade_date")
                        or str(out.get("timestamp") or now_iso)[:10],
                    )
                tenant_id = (
                    out.get("tenant_id")
                    or out["metadata"].get("tenant_id")
                    or b_dict.get("tenant_id")
                    or binding_metadata.get("tenant_id")
                    or os.getenv("PANTHEON_TENANT_ID", "default")
                )
                environment = (
                    out.get("environment")
                    or out["metadata"].get("environment")
                    or b_dict.get("environment")
                    or b_dict.get("deployment_stage")
                    or b_dict.get("deployment_mode")
                    or binding_metadata.get("environment")
                    or "paper"
                )
                out["tenant_id"] = str(tenant_id)
                out["environment"] = str(environment).strip().lower()
                out["metadata"].setdefault("tenant_id", str(tenant_id))
                out["metadata"].setdefault(
                    "environment", str(environment).strip().lower()
                )

            if settled_fill is not None and isinstance(out.get("metadata"), dict):
                # Delayed settlement: the only price is the real, reconciled D+1 first-bar
                # open (never D's close); the stale decision-bar market_data is replaced.
                fill_price = float(settled_fill["price"])
                out["metadata"].pop("close", None)
                decision_bar = out["metadata"].get("market_data")
                if out["metadata"].get("portfolio_member_views") and isinstance(decision_bar, Mapping):
                    # The member virtual books date the decision on its own session, not on the
                    # settlement's; the order path below only ever sees the settlement price.
                    out["metadata"]["decision_market_data"] = dict(decision_bar)
                out["metadata"]["market_price"] = fill_price
                out["metadata"]["market_data"] = {
                    "price": fill_price,
                    "event_time": settled_fill.get("bar_start"),
                    "source_ref": out["metadata"].get("market_input_ref"),
                    "price_observed_at": settled_fill.get("price_observed_at"),
                    "settlement_mode": "delayed_simulated",
                }
                out["metadata"]["settlement_status"] = STATUS_SETTLED
                out["metadata"]["settlement_mode"] = "delayed_simulated"
                out["metadata"]["price_observed_at"] = settled_fill.get("price_observed_at")
                out["metadata"]["is_live_fill_evidence"] = False
                out["timestamp"] = now_iso

            grading_to_mark: list[tuple[str, dict[str, Any]]] = []
            grading_input = expression.get("grading") if isinstance(expression, Mapping) else None
            if isinstance(grading_input, Mapping) and isinstance(out.get("metadata"), dict):
                from services.execution.lean_runtime.instrument_candidates import (
                    normalize_underlying_code,
                )

                try:
                    grading_underlying = normalize_underlying_code(str(out.get("symbol") or ""))
                except ValueError:
                    grading_underlying = ""
                grading_rows, grading_diagnostics, grading_to_mark = collect_counterfactual_grading(
                    store,
                    event_time=out["metadata"].get("market_input_event_time"),
                    closes=grading_input["closes"],
                    symbol_underlying=grading_underlying,
                    now_iso=now_iso,
                    decision_id_for_bar=grading_input["decision_id_for_bar"],
                    carrier_decision_id=str(out.get("decision_id") or ""),
                )
                if grading_rows:
                    out["metadata"][COUNTERFACTUAL_ROWS_KEY] = grading_rows
                if grading_diagnostics:
                    out["metadata"][COUNTERFACTUAL_GRADING_KEY] = grading_diagnostics

            if daily_pending is not None:
                return self._park_pending_intraday(
                    store, binding_id, str(out.get("decision_id") or ""), daily_pending, out,
                    grading_marks=grading_to_mark,
                    lifecycle_binding=b_dict,
                )

            if isinstance(out.get("metadata"), dict):
                # Declared leg count: the consumer executes a complete batch in the same drain
                # instead of waiting for the legacy three-tick rebalance timeout.
                out["metadata"].setdefault("rebalance_batch_size", _decision_leg_count(out))

            batch = dsp.produce(
                out,
                now_iso=now_iso,
                strategy_id=out.get("strategy_id"),
                source_worker=out.get("source_worker", "paper-signal-producer"),
                binding_id=binding_id,
                runtime_id=b_dict.get("runtime_id"),
                run_id=out.get("run_id"),
            )
            enqueued = batch.count
            if enqueued:
                for graded_id, graded_state in grading_to_mark:
                    store.put_decision_record(
                        _grading_record_id(graded_id),
                        {**graded_state, "carried_by_signal_id": out.get("signal_id")},
                    )

        if enqueued:
            log.info(
                "paper_signal_producer enqueued %d signal(s) for binding %s",
                enqueued,
                binding_id,
            )
        return enqueued

    @staticmethod
    def _shared_successor(binding, by_id):
        """Explicit forward publication lineage only; never infer a successor by pool."""
        origin = binding
        seen = {binding["binding_id"]}
        while binding.get("status") == "retired":
            successor = by_id.get(binding.get("replacement_binding_id"))
            if not successor or successor["binding_id"] in seen:
                return None
            if _is_trader_servant_paper_book_binding(successor):
                return None
            for field in ("runtime_id", "capital_pool_id"):
                if not origin.get(field) or origin[field] != successor.get(field):
                    return None
            for field in ("tenant_id", "persona_id"):
                old = origin.get(field) or (origin.get("metadata") or {}).get(field)
                new = successor.get(field) or (successor.get("metadata") or {}).get(field)
                if old != new:
                    return None
            if successor.get("deployment_mode") != "paper":
                return None
            seen.add(successor["binding_id"])
            binding = successor
        return binding if binding.get("status") in {"active", "paused"} else None

    @staticmethod
    def _operator_paused_source(source):
        metadata = source.get("metadata") or {}
        window = metadata.get("operator_pause_window") or {}
        admission_reason = (metadata.get("session_admission") or {}).get("reason_code")
        return (source.get("status") == "paused" and source.get("deployment_mode") == "paper"
                and not source.get("replacement_binding_id")
                and not _is_trader_servant_paper_book_binding(source)
                and window.get("reason_code") == "operator_requested_pause"
                and bool(window.get("paused_at")) and not window.get("resumed_at")
                and admission_reason in {None, "operator_requested_pause"})

    @staticmethod
    def _hold_deadline_reached(source, pending, now):
        retired = source.get("status") == "retired"
        if not retired and not PaperSignalProducer._operator_paused_source(source):
            return False
        plan = pending["plan"]
        # The index uses the source bar day; records use the later decision
        # clock. Either bound can win after late data or a long market holiday.
        return (now >= parse_ts(plan["decision_time"]) + timedelta(days=29)
                or (now.astimezone(TAIPEI_TZ).date() - date.fromisoformat(plan["decision_day"])).days >= PENDING_DISCOVERY_DAYS - 1
                or (retired and now >= parse_ts(source["retired_at"]) + timedelta(days=PENDING_DISCOVERY_DAYS - 1)))

    def _hold_paused(self, source, destination, now, store, decision_ids=None):
        """Hold without settlement writes, except the explicit bounded-retention close.

        Close one day before either discovery or the existing 30-day record TTL
        ends. This uses frozen decision/index clocks, never the first observation.
        """
        for did in (decision_ids if decision_ids is not None else self._pending_ids(source, now, store)):
            pending = store.get_decision_record(did + PENDING_RECORD_SUFFIX)
            if not isinstance(pending, Mapping):
                continue
            existing = store.get_decision_record(did + SETTLEMENT_RECORD_SUFFIX)
            if existing:
                if (existing.get("hold_reason") == "operator_paused_hold"
                        and existing.get("status") == STATUS_EXPIRED
                        and isinstance(pending.get("decision_out"), Mapping)):
                    journey = self._decision_journey(store, source, pending)
                    self._emit_decision_state(store, did, journey)
                    self._emit_decision_state(store, did, journey, existing)
                continue
            standalone = source.get("status") != "retired" and self._operator_paused_source(source)
            self.settlement_waits.append({"binding_id": source["binding_id"], "decision_id": did,
                "target_open": pending["plan"]["execution_target_bar_start"],
                "reason": "operator_paused_hold" if standalone else "successor_paused"})
            if not self._hold_deadline_reached(source, pending, now):
                continue
            if standalone:
                window = (source.get("metadata") or {})["operator_pause_window"]
                covered = (operator_pause_covers_target(pending, window)
                           and parse_ts(pending["plan"]["execution_target_bar_start"]) <= now)
                context = {"reason": "operator_paused" if covered else "held_past_retention",
                           "hold_reason": "operator_paused_hold",
                           "operator_pause_window": dict(window)}
            else:
                context = {"reason": "held_past_discovery_window",
                    "retired_at": source["retired_at"], "retired_binding_id": source["binding_id"],
                    "replacement_binding_id": destination["binding_id"],
                    "release_binding": self._lifecycle_binding(destination)}
            settled = store.put_decision_record(did + SETTLEMENT_RECORD_SUFFIX, {
                **pending, "status": STATUS_EXPIRED, "fill": None,
                "expired_at": now.isoformat(),
                "target_day": pending["plan"]["target_day"],
                **context,
            })
            if isinstance(pending.get("decision_out"), Mapping):
                journey = self._decision_journey(store, source, pending)
                self._emit_decision_state(store, did, journey)
                self._emit_decision_state(store, did, journey, settled)

    def tick(self, bindings: Sequence[Any], now_iso: str) -> dict[str, int]:
        """Settle shared queues in target-open order, then create current decisions."""
        by_id = {_binding_dict_from_obj(b)["binding_id"]: _binding_dict_from_obj(b) for b in bindings}
        self._degraded_by_binding = {}
        self._observed_failures = {}
        self.unfinished_bindings = set(by_id)
        self.settlement_waits = []
        now = parse_ts(now_iso)
        # Query governed tw_corporate_action at most once per tick across all parked symbols.
        all_unsettled_pending: list[Mapping[str, Any]] = []
        if self._corporate_action_store_available():
            for binding in by_id.values():
                if _is_trader_servant_paper_book_binding(binding):
                    continue
                if binding.get("status") == "retired" and not _recently_retired_paper_binding(binding, now):
                    continue
                store = self._store_for(binding)
                getter = getattr(store, "get_decision_record", None)
                if not callable(getter):
                    continue
                for did in self._pending_ids(binding, now, store):
                    if getter(did + ENQUEUED_RECORD_SUFFIX) is not None:
                        continue
                    if getter(did + SETTLEMENT_RECORD_SUFFIX) is not None:
                        continue
                    rec = getter(did + PENDING_RECORD_SUFFIX)
                    if isinstance(rec, Mapping):
                        all_unsettled_pending.append(rec)
        self._tick_corporate_action_data = self._query_corporate_actions_for_pending(
            all_unsettled_pending, now
        )
        try:
            groups = {}
            for binding in by_id.values():
                if (binding.get("status") != "retired" or _is_trader_servant_paper_book_binding(binding)
                        or not _recently_retired_paper_binding(binding, now)):
                    continue
                successor = self._shared_successor(binding, by_id)
                if successor:
                    groups.setdefault(successor["binding_id"], []).append(binding)
            counts = {}
            for destination_id, origins in groups.items():
                destination = by_id[destination_id]
                sources = [*origins, destination]
                for source in sources:
                    counts[source["binding_id"]] = 0
                    self._degraded_by_binding.pop(source["binding_id"], None)
                bid = destination_id
                try:
                    if destination.get("status") == "paused":
                        for source in sources:
                            self._hold_paused(source, destination, now, self._store_for(source))
                        self.unfinished_bindings.difference_update(source["binding_id"] for source in sources)
                        continue
                    schedule = []
                    for source in sources:
                        bid = source["binding_id"]
                        store = self._store_for(source)
                        for did in self._pending_ids(source, now):
                            pending = store.get_decision_record(did + PENDING_RECORD_SUFFIX)
                            if isinstance(pending, Mapping):
                                target_open = parse_ts(pending["plan"]["execution_target_bar_start"])
                                if source.get("status") == "retired" and target_open >= parse_ts(source["retired_at"]):
                                    # This terminal outcome needs no price or ordered mark.
                                    # Close/retry it before a missing official open can hold
                                    # the shared release schedule, regardless of binding id.
                                    self._supersede_one(store, source, did)
                                    continue
                                schedule.append((target_open, bid, did))
                    schedule.sort()
                    for target_open, bid, did in schedule:
                        source = by_id[bid]
                        counts[bid] += self.settle_pending_intraday(
                            source, now_iso, replacement_binding=destination if bid != destination_id else None,
                            decision_ids=[did],
                        )
                        store = self._store_for(source)
                        if store.get_decision_record(did + SETTLEMENT_RECORD_SUFFIX) is None:
                            # Do not let a newer mark overtake an earlier missing official open.
                            # A future target, or a pending target with no later mark to hold,
                            # is ordinary pending settlement and does not degrade health.
                            if target_open <= now and schedule[-1][0] > target_open:
                                self.settlement_waits.append({
                                    "binding_id": bid, "decision_id": did,
                                    "target_open": target_open.isoformat(),
                                    "reason": "earlier_target_settlement_pending",
                                })
                            break
                except Exception as exc:
                    # A failed old index/release holds this shared queue's later marks,
                    # while current decision production and unrelated queues continue.
                    self._set_binding_failure(bid, "intraday_settlement_unavailable: " + type(exc).__name__)
                counts[destination_id] += self._produce_current(destination, destination_id, now_iso)
                self.unfinished_bindings.difference_update(source["binding_id"] for source in sources)
            for binding in bindings:
                bid = _binding_dict_from_obj(binding)["binding_id"]
                if bid not in counts:
                    counts[bid] = self.produce(binding, now_iso)
                self.unfinished_bindings.discard(bid)
            self._log_binding_recoveries()
            return counts
        finally:
            self._tick_corporate_action_data = None


# ---------------------------------------------------------------------------
# Deployable runner / Binding Discovery
# ---------------------------------------------------------------------------

def fetch_eligible_paper_bindings(
    runtime_manager_url: str,
    token: str | RuntimeManagerAuthConfig | None = None,
    *,
    auth: RuntimeManagerAuthConfig | None = None,
    raise_on_error: bool = False,
    now_iso: str | None = None,
    require_retired_complete: bool = False,
    discovery_snapshot: list[Any] | None = None,
    include_paused_for_acceptance: bool = False,
) -> list[dict[str, Any]]:
    """Fetch active paper bindings, retirees, paused successors and operator holds.

    Production isolates retired read failures. Read-only acceptance may require
    complete retirement discovery so a partial read cannot become a false pass.
    """
    import urllib.parse
    import urllib.request
    import json

    if not runtime_manager_url:
        return []

    if auth is not None:
        resolved_auth = auth
    elif isinstance(token, RuntimeManagerAuthConfig):
        resolved_auth = token
    elif token is not None and str(token).strip():
        resolved_auth = resolve_runtime_manager_auth(token=token)
    else:
        resolved_auth = resolve_runtime_manager_auth()

    def _request_headers() -> dict[str, str]:
        hdrs = {"Accept": "application/json"}
        if resolved_auth.configured or resolved_auth.source == "token_file":
            hdrs.update(resolved_auth.headers())
        return hdrs

    def _hydrate(binding: Mapping[str, Any]) -> dict[str, Any]:
        binding_id = str(binding.get("binding_id") or "").strip()
        if not binding_id:
            raise ValueError("desired-state binding_id is required")
        detail_url = (
            f"{runtime_manager_url.rstrip('/')}/api/runtime-bindings/"
            f"{urllib.parse.quote(binding_id, safe='')}"
        )
        detail_req = urllib.request.Request(detail_url, headers=_request_headers(), method="GET")
        with urllib.request.urlopen(detail_req, timeout=10) as detail_resp:
            detail = json.loads(detail_resp.read().decode("utf-8"))
        if detail.get("binding_id") != binding_id or detail.get("status") != binding["status"]:
            raise ValueError(
                f"authoritative RuntimeBinding {binding_id!r} changed identity or status"
            )
        return detail

    url = f"{runtime_manager_url.rstrip('/')}/api/runtime-fleet/desired-state?stage=paper&include_excluded=true"
    try:
        now = parse_ts(now_iso, field="now") if now_iso else datetime.now(timezone.utc)
        req = urllib.request.Request(url, headers=_request_headers(), method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if not isinstance(payload, Mapping) or not isinstance(payload.get("bindings"), list):
            raise ValueError("runtime-manager desired-state bindings must be an array")
        bindings = [
            binding
            for binding in payload["bindings"]
            if binding.get("status") == "active"
        ]
        if discovery_snapshot is not None:
            discovery_snapshot.extend(bindings)
            discovery_snapshot.extend(b for b in payload.get("excluded", [])
                                      if _recently_retired_paper_binding(b, now))
        # Preserve the active snapshot's existing all-or-nothing admission.
        hydrated = [_hydrate(binding) for binding in bindings]
    except Exception as e:
        if raise_on_error:
            raise  # the runner logs tick failure transitions once
        log.warning("Failed to fetch paper bindings from runtime-manager: %s", e)
        return []

    # Retirement is independent of active production. A stale or unreadable
    # retired record must never discard the successfully admitted active set.
    summaries = {b["binding_id"]: b for b in [*payload["bindings"], *payload.get("excluded", [])]}
    children = {(b.get("metadata") or {}).get("replacement_parent_binding_id"): b["binding_id"]
                for b in summaries.values() if (b.get("metadata") or {}).get("replacement_kind") == "forward"}
    details = {b["binding_id"]: b for b in hydrated}
    lineage_ids = set()

    def hydrate_lineage(summary, seen):
        bid = summary["binding_id"]
        lineage_ids.add(bid)
        if bid in seen:
            raise ValueError("cyclic forward binding lineage")
        if bid not in details:
            details[bid] = _hydrate(summary)
        detail = details[bid]
        if detail.get("status") == "retired":
            detail["replacement_binding_id"] = children.get(bid)
            child = summaries.get(children.get(bid))
            if child and child.get("status") in {"active", "paused", "retired"}:
                hydrate_lineage(child, seen | {bid})
        return detail

    for binding in payload.get("excluded", []):
        try:
            if _is_trader_servant_paper_book_binding(binding) or not _recently_retired_paper_binding(binding, now):
                continue
            # The summary must expose retired_at before any detail request;
            # missing/invalid timestamps are skipped, never probed unboundedly.
            detail = hydrate_lineage(binding, set())
            if _is_trader_servant_paper_book_binding(detail) or not _recently_retired_paper_binding(detail, now):
                continue
            successor = PaperSignalProducer._shared_successor(detail, details)
            if successor and successor.get("status") == "paused" and successor not in hydrated:
                hydrated.append(successor)
                if discovery_snapshot is not None:
                    discovery_snapshot.append(successor)
            if detail not in hydrated:
                hydrated.append(detail)
        except Exception as exc:
            log.warning("Skipping retired paper binding %s: %s", binding.get("binding_id"), exc)
            if require_retired_complete:
                raise ValueError("retired paper binding discovery incomplete") from exc
    for binding in summaries.values():
        standalone_hold = (binding["binding_id"] not in lineage_ids
                           and PaperSignalProducer._operator_paused_source(binding)
                           and not children.get(binding["binding_id"]))
        if standalone_hold or (include_paused_for_acceptance and
                binding.get("status") == "paused" and binding.get("deployment_mode") == "paper"):
            try:
                detail = details.get(binding["binding_id"]) or _hydrate(binding)
                if detail not in hydrated and (include_paused_for_acceptance or
                        PaperSignalProducer._operator_paused_source(detail)):
                    hydrated.append(detail)
                    if discovery_snapshot is not None:
                        discovery_snapshot.append(detail)
            except Exception:
                # A missing hold must not silently lose its records to the TTL.
                if raise_on_error or include_paused_for_acceptance:
                    raise
                log.warning("Failed to fetch operator-paused paper binding %s", binding["binding_id"])
    return hydrated


_ACCEPTED_SUBMISSION_NO_TRADE_REASONS = frozenset({
    "position_already_closed",
    "already_at_target",
    "no_trade_at_submission",
})


def _submission_no_trade_reason(event, metadata):
    if event.get("event_type") != "paper_order_simulated":
        return None
    qty = event.get("quantity")
    if isinstance(qty, bool) or not isinstance(qty, (int, float)) or qty != 0:
        return None
    if any(part.get("submitted_to_broker") is True
           for part in (event, metadata, event.get("metrics") or {})):
        return None
    order_status = metadata.get("order_status") if "order_status" in metadata else event.get("order_status")
    if order_status != "not_submitted":
        return None
    for candidate in (
        metadata.get("noop_reason"),
        metadata.get("reason_code"),
        metadata.get("reason"),
        event.get("broker_submission_status"),
        metadata.get("broker_submission_status"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            reason = candidate.strip()
            return reason if reason in _ACCEPTED_SUBMISSION_NO_TRADE_REASONS else None
    return None


class _RetirementWorkerMissing(ValueError):
    """No rolling event window for this exact historical destination."""


def _retirement_runtime(runtime_id: str, binding_id: str) -> dict[str, Any]:
    """Resolve a single running worker and check it did not change during the GET."""
    from urllib.parse import urlsplit
    from urllib.request import Request, urlopen

    base = (os.getenv("PANTHEON_PAPER_FLEET_RECONCILER_URL") or "http://paper-fleet-reconciler:8011").rstrip("/")
    origin = urlsplit(base)
    if origin.scheme not in {"http", "https"} or not origin.hostname:
        raise ValueError("invalid fleet origin")

    def read(url):
        with urlopen(Request(url, method="GET"), timeout=20) as response:
            return json.load(response)

    def worker_identity():
        fleet = read(base + "/api/fleet/state")
        if fleet.get("reconciler") != "paper_fleet_reconciler" or fleet.get("is_leader") is not True:
            raise ValueError("paper fleet leader unavailable")
        workers = fleet["workers"]
        matches = [w for w in workers if w.get("binding_id") == binding_id]
        if not matches:
            raise _RetirementWorkerMissing("missing paper worker")
        if len(matches) != 1:
            raise ValueError("ambiguous paper worker")
        worker = matches[0]
        port = worker.get("port")
        if (worker.get("runtime_id") != runtime_id or worker.get("status") != "running"
                or type(port) is not int or not 1 <= port <= 65535
                or any(w is not worker and w.get("port") == port and w.get("status") == "running"
                       for w in workers)
                or not worker.get("pid") or not worker.get("started_at")
                or not fleet.get("fence_token") or worker.get("fence_token") != fleet["fence_token"]):
            raise ValueError("invalid paper worker")
        return (port, worker["pid"], worker["started_at"], worker.get("monitoring_session_id"),
                fleet["reconciler_id"], fleet["fence_token"])

    identity = worker_identity()
    host = f"[{origin.hostname}]" if ":" in origin.hostname else origin.hostname
    runtime = read(f"{origin.scheme}://{host}:{identity[0]}/api/runtime/state")
    if worker_identity() != identity:
        raise ValueError("paper worker replaced during read")
    return runtime


_RETIREMENT_OUTCOMES = ("paper_order_simulated", "paper_fill_simulated", "order_rejection")


def _retirement_outcomes(events, sid, duplicate_ids):
    outcomes = []
    for event in events:
        meta = event.get("metadata") or {}
        if event.get("event_type") not in _RETIREMENT_OUTCOMES or sid not in (event.get("signal_id"), meta.get("signal_id")):
            continue
        if event["event_type"] != "order_rejection" and meta.get("noop_reason") == "duplicate_signal_id":
            # A retry is ignorable only if it does not claim the original event's ID.
            if event.get("event_id"):
                duplicate_ids.add(event["event_id"])
            continue
        outcomes.append(event)
    return outcomes


def _same_retirement_outcome(recent, retained):
    """Compare OrderEvent.to_dict with its enriched lifecycle payload."""
    if not recent.get("event_id") or recent["event_id"] != retained.get("event_id"):
        return False
    # Telemetry moves broker fields into metadata and action into metrics.
    # Lifecycle envelopes and other producer-added fields need not be identical.
    def proof(event):
        meta = event.get("metadata") or {}
        metrics = event.get("metrics") or {}
        return (
            event["event_type"], event.get("created_at"), event.get("symbol", meta.get("symbol")),
            event.get("action", metrics.get("action")),
            event.get("broker_submission_status", meta.get("broker_submission_status")),
            any(part.get("submitted_to_broker") is True for part in (event, meta, metrics)),
            meta.get("signal_id"), meta.get("decision_id"),
            meta.get("journey_id") or (meta.get("correlation_envelope") or {}).get("journey_id"),
            meta.get("order_status", event.get("order_status")), meta.get("decision_status"),
            meta.get("noop_reason"), meta.get("reason_code"), meta.get("reason"),
            meta.get("resized_at_submission") is True, meta.get("resized_quantity"),
        )

    if proof(recent) != proof(retained):
        return False
    # Older telemetry (including fills) can lack the order-level field.
    # Compare originals only, never substitute a fill or requested amount.
    a, b = recent.get("quantity"), retained.get("quantity")
    if a is not None and b is not None and (type(a) not in (int, float) or type(b) not in (int, float) or a != b):
        return False
    if recent["event_type"] == "paper_fill_simulated":
        metrics = retained.get("metrics") or {}
        for field, metric in (("quantity", "fill_quantity"), ("fill_price", "fill_price")):
            if recent.get(field) is not None and metric in metrics and recent[field] != metrics[metric]:
                return False
    return True


def _retirement_history(signal_ids):
    """Read every retained outcome for the scoped signals. The source fails closed."""
    import asyncio
    from services.trade_journey.hosted_lifecycle_probe import AsyncpgTelemetrySource

    source = AsyncpgTelemetrySource(os.environ["TELEMETRY_DB_DSN"], row_limit=2000,
                                    query_types=_RETIREMENT_OUTCOMES)
    by_signal = {}
    for row in asyncio.run(source.snapshot_signals(signal_ids)):
        event = row["payload"]
        # snapshot_signals has already rejected rows whose two signal IDs disagree.
        sid = event.get("signal_id") or event["metadata"]["signal_id"]
        by_signal.setdefault(sid, []).append(event)
    return by_signal


class _ReleaseLineageError(ValueError):
    """Only fixed report codes belong here. Never include binding or parser data."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _retirement_scope(binding):
    """RuntimeBinding detail carries tenant/persona in metadata on hosted."""
    meta = binding.get("metadata") or {}
    scope = []
    for field in ("tenant_id", "persona_id", "runtime_id", "capital_pool_id"):
        value = binding.get(field)
        if field in ("tenant_id", "persona_id"):
            value = value or meta.get(field)
        if not value:
            raise _ReleaseLineageError("missing_required_field")
        if any(part.get(field, value) != value for part in (binding, meta)):
            raise _ReleaseLineageError("inconsistent_binding_scope")
        scope.append(value)
    if (binding.get("deployment_mode") != "paper" or binding.get("execution_mode", "paper") != "paper"
            or binding.get("deployment_stage", "paper") != "paper" or meta.get("deployment_mode", "paper") != "paper"
            or not binding.get("artifact_version") or _is_trader_servant_paper_book_binding(binding)):
        raise _ReleaseLineageError("invalid_paper_binding")
    return scope


def _release_destination(source, by_id, children, settled, marker, released, did):
    """Stop at the recorded destination, even if it has since been replaced."""
    dest_id = marker.get("released_to_binding_id")
    snapshot = settled.get("release_binding")
    origin = marker.get("decision_origin") or {}
    if not dest_id or dest_id not in by_id:
        raise _ReleaseLineageError("missing_destination")
    # Missing required keys have a separate diagnostic. Older records can
    # legitimately omit the settlement decision ID and the origin projection.
    if (dest_id == source["binding_id"] or marker["decision_id"] != did
            or settled.get("decision_id", did) != did or settled["replacement_binding_id"] != dest_id
            or origin.get("replacement_binding_id", dest_id) != dest_id
            or settled["target_open_before_retirement"] is not True
            or parse_ts(settled["retired_at"]) != parse_ts(source["retired_at"])
            or any(origin.get(k, source.get(k)) != source.get(k)
                   for k in ("binding_id", "artifact_id", "artifact_version", "retired_at"))):
        raise _ReleaseLineageError("inconsistent_release_records")

    scope = _retirement_scope(source)

    def check_chain(binding):
        if _retirement_scope(binding) != scope or binding.get("rollback_parent"):
            raise _ReleaseLineageError("cross_chain")

    seen = {source["binding_id"]}
    parent = source
    # deploy() timestamps a child just before atomic cutover(). Both the
    # effective time and its parent's retirement must have been reached.
    start = parse_ts(source["effective_at"])
    while True:
        if parent.get("status") != "retired":
            # The chain ended before the recorded destination. An active or
            # paused tail has no retirement timestamp to parse.
            check_chain(by_id[dest_id])
            raise _ReleaseLineageError("invalid_forward_cutover")
        cutover = parse_ts(parent["retired_at"])
        child_id = parent["replacement_binding_id"]
        if (child_id in seen or children.get(parent["binding_id"]) != [child_id]
                or cutover <= start or (released and cutover > released)):
            if child_id and child_id not in by_id:
                raise _ReleaseLineageError("missing_destination")
            raise _ReleaseLineageError("invalid_forward_cutover")
        child = by_id[child_id]
        check_chain(child)
        effective = parse_ts(child["effective_at"])
        if effective < start or (released and effective > released):
            raise _ReleaseLineageError("invalid_effective_time")
        start = max(effective, cutover)
        if child_id == dest_id:
            break
        seen.add(child_id)
        parent = child

    if child.get("status") == "retired":
        end = parse_ts(child["retired_at"])
        if end <= start or (released and released >= end) or child.get("replacement_binding_id") in seen:
            raise _ReleaseLineageError("destination_already_retired")
    elif child.get("status") not in ("active", "paused") or child.get("retired_at"):
        raise _ReleaseLineageError("invalid_destination_interval")

    # The snapshot is an identity projection. In particular, hosted tenant_id
    # in metadata is checked on every edge above but is absent from this projection.
    if snapshot is not None:
        expected = PaperSignalProducer._lifecycle_binding(child)
        actual = dict(snapshot)
        if (parse_ts(actual.pop("effective_at")) != parse_ts(expected.pop("effective_at"))
                or actual != expected):
            raise _ReleaseLineageError("snapshot_mismatch")
    return child


def _release_admission(destination, released):
    """Latest transitions only. A later pause cannot describe its preceding interval."""
    meta = destination.get("metadata") or {}
    admission = meta.get("session_admission") or {}
    operator = meta.get("operator_pause_window") or {}
    # Operator resume clears session_admission.paused_at. Market pauses
    # instead record observed_at (source_event_time is the market clock).
    resumed = parse_ts(admission["resumed_at"]) if admission.get("resumed_at") else None
    incomplete = False
    for window in (operator, admission):
        if not window:
            continue
        since = window.get("paused_at")
        if window is admission and window.get("reason_code") not in (None, "operator_requested_pause"):
            since = window.get("observed_at") or since
        if not since:
            if window is operator or window.get("reason_code"):
                incomplete = True
            continue
        start = parse_ts(since)
        end = parse_ts(window["resumed_at"]) if window.get("resumed_at") else None
        if end and end < start:
            raise ValueError("invalid pause window")
        if start <= released and (not end or released < end):
            return "paused"
    if not incomplete and resumed and parse_ts(destination["effective_at"]) <= resumed <= released:
        return "resumed"
    return "unknown"


def _retirement_recent(runtime_for, destination):
    """Validate the rolling window's owner separately from historical admission."""
    runtime_id, dest_id = destination["runtime_id"], destination["binding_id"]
    try:
        runtime = runtime_for(runtime_id, dest_id)
    except _RetirementWorkerMissing:
        return "release_worker_missing", []
    except (OSError, ValueError, KeyError, TypeError):
        return "runtime_read_failed", []
    if runtime is None:
        return "release_worker_missing", []
    lookup = runtime.get("binding_lookup") or {}
    context = runtime.get("runtime_context") or {}
    if (runtime.get("runtime_package") != "paper_execution_runtime"
            or runtime.get("runtime_mode") != "paper"
            or runtime.get("runtime_id") != runtime_id
            or lookup.get("binding_id") != dest_id
            or lookup.get("status") != "active"
            or lookup.get("capital_pool_id") != destination["capital_pool_id"]
            or any(lookup.get(k, destination.get(k)) != destination.get(k)
                   for k in ("artifact_id", "artifact_version", "deployment_mode"))
            or (context.get("loaded") and (context.get("runtime_binding_id") != dest_id
                                           or context.get("runtime_id") != runtime_id))):
        return "runtime_identity", []
    return None, (runtime.get("paper_state") or {}).get("recent_order_events") or []


def _release_clocks_valid(pending, fill, released, destination, event, now):
    try:
        target = parse_ts(pending["plan"]["execution_target_bar_start"])
        observed = parse_ts(fill["price_observed_at"])
        created = parse_ts(event["created_at"])
        # Paper OrderEvent truncates the execution clock to whole seconds.
        return (parse_ts(fill["bar_start"]) == target
                and target <= observed <= parse_ts(pending["plan"]["expires_at"])
                and (not released or (observed <= released and released.replace(microsecond=0) <= created))
                and created <= now
                and (not destination.get("retired_at") or created < parse_ts(destination["retired_at"])))
    except (KeyError, ValueError):
        return False


_RETIREMENT_FIELDS = {"retired_binding_id", "retired_at", "replacement_binding_id",
                      "target_open_before_retirement", "release_binding"}


def _self_release(binding, did, settled, marker):
    """An explicit source destination can also carry a same-binding pause origin."""
    bid = binding["binding_id"]
    if (marker.get("released_to_binding_id") != bid or marker.get("decision_id") != did
            or settled.get("decision_id", did) != did or settled.get("binding_id", bid) != bid
            or (settled.get("decision_out") or {}).get("binding_id", bid) != bid):
        return False
    origin = marker.get("decision_origin")
    if origin is not None and (not isinstance(origin, Mapping) or origin.get("binding_id") != bid
                               or origin.get("replacement_binding_id") != bid or origin.get("retired_at") is not None):
        return False
    try:
        return ("released_at" not in marker
                or parse_ts(settled["fill"]["price_observed_at"]) <= parse_ts(marker["released_at"])
                < parse_ts(binding["retired_at"]))
    except (KeyError, TypeError, ValueError):
        return False


def _original_settlement(binding, did, pending, settled, marker, journey):
    """The pre-cutover writer marked only the decision and enqueue count.

    A price clock dates the observation, never execution. Require the frozen
    park and settlement to independently identify the original binding.
    """
    try:
        bid = binding["binding_id"]
        out = pending["decision_out"]
        sid = out["signal_id"]
        frozen = settled["decision_out"]
        parked = parse_ts(journey["parked_at"])
        target = parse_ts(pending["plan"]["execution_target_bar_start"])
        fill = settled["fill"]
        observed = parse_ts(fill["price_observed_at"])
        retired = parse_ts(binding["retired_at"])
        if (marker["decision_id"] != did or type(marker["enqueued"]) is not int or marker["enqueued"] < 0
                or not isinstance(sid, str) or not sid or not journey["journey_id"]
                or journey["binding"]["binding_id"] != bid or frozen["binding_id"] != bid
                or journey["binding"]["artifact_version"] != binding["artifact_version"]
                or settled.get("reason") or "expired_at" in settled):
            return False
        # settle() copies the parked decision. Any conflicting projection or
        # replacement context rules out the original-only writer.
        if any(settled[k] != pending[k] for k in ("decision_out", "plan") if k in settled):
            return False
        expected = {"binding_id": bid, "decision_id": did, "signal_id": sid,
                    "artifact_version": binding["artifact_version"], "journey_id": journey["journey_id"]}
        for part in (pending, out, settled, frozen, journey, journey["binding"],
                     journey.get("metadata") or {}, out.get("metadata") or {}, frozen.get("metadata") or {}):
            if (_RETIREMENT_FIELDS.intersection(part) or "decision_origin" in part
                    or "released_at" in part or "released_to_binding_id" in part
                    or any(part.get(k, v) != v for k, v in expected.items())):
                return False
        return (parse_ts(fill["bar_start"]) == target
                and parse_ts(pending["plan"]["decision_time"]) == parked
                and parked < target <= observed < retired
                and observed <= parse_ts(pending["plan"]["expires_at"])
                and ("settled_at" not in settled or observed <= parse_ts(settled["settled_at"]) < retired))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _original_outcome(binding, row, settled, events):
    """Retain original rejections and fills as diagnostics only."""
    duplicate_ids = set()
    originals = _retirement_outcomes(events, row["signal_id"], duplicate_ids)
    if not originals:
        return "not_retained"
    event = originals[0]
    meta = event.get("metadata") or {}
    try:
        tenant, persona, runtime, pool = _retirement_scope(binding)
        expected = {"binding_id": binding["binding_id"], "decision_id": row["decision_id"],
                    "signal_id": row["signal_id"], "journey_id": row["journey_id"],
                    "runtime_id": runtime, "capital_pool_id": pool, "tenant_id": tenant, "persona_id": persona,
                    "artifact_version": binding["artifact_version"], "execution_mode": "paper"}
        created = parse_ts(event["created_at"])
        observed = parse_ts(settled["fill"]["price_observed_at"])
        if (len(originals) != 1 or not event.get("event_id") or event["event_id"] in duplicate_ids
                or event.get("binding_id") != binding["binding_id"]
                or event.get("decision_id") != row["decision_id"]
                or any(part.get(k, v) != v for part in (event, meta) for k, v in expected.items())
                or (event.get("authority_refs") or {}).get("persona_id", persona) != persona
                or (meta.get("correlation_envelope") or {}).get("journey_id", row["journey_id"]) != row["journey_id"]
                or not observed.replace(microsecond=0) <= created < parse_ts(binding["retired_at"])):
            return "conflict"
    except (AttributeError, KeyError, TypeError, ValueError):
        return "conflict"
    row["event_id"] = event["event_id"]
    return event["event_type"]


def _hold_noop(event, metadata, qty):
    metrics = event.get("metrics") or {}
    return (event["event_type"] == "paper_order_simulated" and metadata.get("noop_reason") == "hold_signal"
            and metadata.get("order_status") == "not_submitted"
            and metadata.get("decision_status", "no_order") == "no_order"
            and all(part.get("action", "hold_signal_noop") == "hold_signal_noop" for part in (event, metrics))
            and not any(part.get("submitted_to_broker") is True for part in (event, metadata, metrics))
            and metrics.get("fill_quantity", 0) == 0 and metrics.get("quantity", 0) == 0
            and not metadata.get("resized_at_submission")
            and (qty is None or (type(qty) in (int, float) and qty == 0)))


def retirement_acceptance_report(bindings, store_for, runtime_for, *, now, since, history=None):
    """Read-only first-publication proof. Never drain queues or replay telemetry.

    Exit 77 means a real publication/outcome is still unobserved; 1 is a mismatch.
    Caller supplies the deployment switch time as ``since``. At most 2000 indexed
    records per binding within the existing 45-day discovery window are read.
    ``history`` is called at most once, for released signals and legacy settlements.
    """
    by_id = {b["binding_id"]: b for b in bindings}
    if len(by_id) != len(bindings):
        raise ValueError("ambiguous binding identity")
    children = {}
    for child in bindings:
        meta = child.get("metadata") or {}
        if meta.get("replacement_kind") == "forward":
            children.setdefault(meta.get("replacement_parent_binding_id"), []).append(child["binding_id"])
    retired = [b for b in bindings if b.get("status") == "retired" and parse_ts(b["retired_at"]) >= since]
    successors = {}
    rows, failures, waiting = [], [], []
    original_decisions = []
    released_decisions = []
    runtime_cache = {}
    proven = 0
    for binding in retired:
        bid = binding["binding_id"]
        store = store_for(bid)
        today = now.astimezone(TAIPEI_TZ).date()
        count = 0
        for back in range(PENDING_DISCOVERY_DAYS):
            slot = 0
            while True:
                entry = store.get_decision_record(index_slot_id(bid, (today - timedelta(days=back)).isoformat(), slot))
                if entry is None:
                    break
                slot += 1
                count += 1
                if count > 2000:
                    raise ValueError("indexed decision bound exceeded")
                did = str(entry["decision_id"])
                pending = store.get_decision_record(did + PENDING_RECORD_SUFFIX)
                if not isinstance(pending, Mapping):
                    continue
                settled = store.get_decision_record(did + SETTLEMENT_RECORD_SUFFIX)
                pre = parse_ts(pending["plan"]["execution_target_bar_start"]) < parse_ts(binding["retired_at"])
                marker = store.get_decision_record(did + ENQUEUED_RECORD_SUFFIX)
                if settled and not _RETIREMENT_FIELDS.intersection(settled):
                    # Unmarked expiries and explicit self-releases are outside
                    # the replacement proof. A settled price alone is not.
                    if marker is None and settled.get("status") == STATUS_EXPIRED:
                        continue
                    if (marker is not None and pre and settled.get("status") == STATUS_SETTLED
                            and _self_release(binding, did, settled, marker)):
                        continue
                row = {"decision_id": did, "retired_binding_id": bid,
                       "target_open_before_retirement": pre, "outcome": (settled or {}).get("status"),
                       "reason": (settled or {}).get("reason")}
                rows.append(row)
                if marker is not None and (not pre or not settled or settled.get("status") != STATUS_SETTLED):
                    failures.append("unexpected_release:" + did)
                    continue
                if marker is None:
                    if bid not in successors:
                        successors[bid] = PaperSignalProducer._shared_successor(binding, by_id)
                    successor = successors[bid]
                if not settled:
                    waiting.append(("successor_paused:" if successor and successor.get("status") == "paused"
                                    else "settlement_pending:") + did)
                    continue
                if not pre or (marker is None and successor is None):
                    if settled.get("reason") != "superseded_by_publication" or settled.get("fill") is not None or marker is not None:
                        failures.append("supersession:" + did)
                    continue
                if settled.get("status") == STATUS_EXPIRED:
                    window = (successor.get("metadata") or {}).get("operator_pause_window")
                    allowed = {"target_session_not_reconciled_by_expiry", "held_past_discovery_window"}
                    if operator_pause_covers_target(pending, window):
                        allowed.add("operator_paused")
                    if settled.get("reason") not in allowed or marker is not None:
                        failures.append("expiry:" + did)
                    else:
                        waiting.append("eligible_decision_expired_without_execution:" + did)
                    continue
                if settled.get("status") != STATUS_SETTLED or not settled.get("fill"):
                    failures.append("settlement:" + did)
                    continue
                if marker is None:
                    waiting.append(("successor_paused:" if successor.get("status") == "paused"
                                    else "release_pending:") + did)
                    continue

                if set(marker) == {"decision_id", "enqueued"}:
                    journey = store.get_decision_record(did + DECISION_JOURNEY_SUFFIX)
                    if _original_settlement(binding, did, pending, settled, marker, journey):
                        row.update(record_scope="original_binding", journey_id=journey["journey_id"],
                                   signal_id=pending["decision_out"]["signal_id"])
                        original_decisions.append((binding, row, settled))
                        continue

                # From here on the current chain tail has no evidentiary role.
                initial_failures, initial_waiting = len(failures), len(waiting)
                try:
                    released = parse_ts(marker["released_at"]) if marker.get("released_at") else None
                    destination = _release_destination(binding, by_id, children, settled, marker, released, did)
                    if released and released > now:
                        raise _ReleaseLineageError("future_release")
                except (KeyError, TypeError, ValueError, AttributeError) as exc:
                    if isinstance(exc, _ReleaseLineageError):
                        row["release_lineage_reason"] = exc.code
                    elif isinstance(exc, KeyError):
                        row["release_lineage_reason"] = "missing_required_field"
                    else:
                        row["release_lineage_reason"] = "invalid_format"
                    failures.append("release_lineage:" + did)
                    continue
                dest_id = destination["binding_id"]
                runtime_id = destination["runtime_id"]
                sid = pending["decision_out"].get("signal_id")
                row.update(released_to_binding_id=dest_id, released_at=marker.get("released_at"),
                           runtime_id=runtime_id, signal_id=sid)
                if not isinstance(sid, str) or not sid:
                    # The history read cannot cover this ID, so recent events cannot pass it.
                    failures.append("invalid_signal_id:" + did)
                    continue
                if settled.get("release_binding") is None:
                    waiting.append("release_snapshot_missing:" + did)
                if not released:
                    waiting.append("release_time_missing:" + did)
                else:
                    try:
                        admission = _release_admission(destination, released)
                    except (ValueError, TypeError, AttributeError):
                        failures.append("invalid_release_admission:" + did)
                    else:
                        row["release_admission"] = admission
                        if admission == "paused":
                            failures.append("released_while_successor_paused:" + did)
                        elif admission == "unknown":
                            waiting.append("release_admission_unknown:" + did)

                released_decisions.append((
                    binding, row, pending, settled, destination, released,
                    len(failures) > initial_failures or len(waiting) > initial_waiting))
    # One scoped read covers every released signal, so wait until all are known.
    signal_ids = sorted({r["signal_id"] for _, r, *_ in released_decisions + original_decisions})
    retained = history(signal_ids) if history is not None and signal_ids else {}
    for binding, row, settled in original_decisions:
        outcome = (_original_outcome(binding, row, settled, retained.get(row["signal_id"], []))
                   if history is not None else "history_unavailable")
        row["original_outcome"] = outcome
        if outcome == "conflict":
            failures.append("original_outcome_conflict:" + row["decision_id"])
    for binding, row, pending, settled, destination, released, has_gap in released_decisions:
        bid, did, sid = binding["binding_id"], row["decision_id"], row["signal_id"]
        dest_id, runtime_id = destination["binding_id"], destination["runtime_id"]
        store = store_for(bid)
        initial_failures, initial_waiting = len(failures), len(waiting)
        # A missing old worker leaves a gap in the overlap check, but
        # must not hide independent retained evidence or other rows.
        key = (runtime_id, dest_id)
        if key not in runtime_cache:
            runtime_cache[key] = _retirement_recent(runtime_for, destination)
        worker_issue, events = runtime_cache[key]
        if worker_issue:
            issues = waiting if worker_issue == "release_worker_missing" else failures
            issues.append(worker_issue + ":" + did)
        duplicate_ids = set()
        recent = _retirement_outcomes(events, sid, duplicate_ids)
        historical = _retirement_outcomes(retained.get(sid, []), sid, duplicate_ids)
        if any(e["event_type"] == "order_rejection" for e in recent + historical):
            failures.append("runtime_rejection:" + did)
            continue
        if not recent and not historical:
            if worker_issue in (None, "release_worker_missing"):
                waiting.append("runtime_outcome_not_retained:" + did)
                if history is not None:
                    waiting.append("runtime_quantity_not_retained:" + did)
            continue
        if (len(recent) > 1 or len(historical) > 1
                or any(e.get("event_id") in duplicate_ids for e in recent + historical)
                or (recent and historical and not _same_retirement_outcome(recent[0], historical[0]))):
            failures.append("runtime_outcome:" + did)
            continue
        event = (recent or historical)[0]
        metadata = event.get("metadata") or {}
        qty = event.get("quantity")
        journey = store.get_decision_record(did + DECISION_JOURNEY_SUFFIX) or {}
        fill = settled["fill"]
        tenant, persona, _, pool = _retirement_scope(destination)
        expected = {"tenant_id": tenant, "runtime_id": runtime_id, "binding_id": dest_id,
                    "signal_id": sid, "decision_id": did, "journey_id": journey.get("journey_id"),
                    "execution_mode": "paper", "capital_pool_id": pool}
        if historical:
            original = historical[0]
            if (not original.get("event_id") or any(original.get(k) != v for k, v in expected.items())
                    or original.get("artifact_version", destination["artifact_version"]) != destination["artifact_version"]
                    or (original.get("authority_refs") or {}).get("persona_id", persona) != persona):
                failures.append("telemetry_identity:" + did)
                continue
            if qty is None:
                qty = original.get("quantity")
        # Recent OrderEvent identity lives mainly in metadata. A valid
        # worker or telemetry envelope cannot override a conflicting ID.
        expected["persona_id"] = persona
        if any(part.get(k, v) != v for outcome in recent + historical
               for part in (outcome, outcome.get("metadata") or {}) for k, v in expected.items()):
            failures.append("runtime_outcome:" + did)
            continue
        if (not event.get("event_id") or not journey.get("journey_id")
                or settled.get("retired_binding_id") != bid
                or not binding.get("artifact_version")
                or (journey.get("binding") or {}).get("binding_id") != bid
                or (journey.get("binding") or {}).get("artifact_version") != binding.get("artifact_version")
                or (settled.get("decision_out") or {}).get("signal_id", sid) != sid
                or metadata.get("signal_id") != sid
                or metadata.get("decision_id") != did
                or (metadata.get("journey_id") or (metadata.get("correlation_envelope") or {}).get("journey_id")) != journey.get("journey_id")):
            failures.append("runtime_outcome:" + did)
            continue
        row.update(event_type=event["event_type"], event_id=event["event_id"],
                   event_reason=metadata.get("noop_reason") or metadata.get("reason_code"))
        if qty is None:
            waiting.append("runtime_quantity_not_retained:" + did)
        if not _release_clocks_valid(pending, fill, released, destination, event, now):
            failures.append("runtime_outcome:" + did)
            continue
        action = pending["decision_out"].get("action")
        if (pending.get("action", action) != action
                or (settled.get("decision_out") or {}).get("action", action) != action):
            failures.append("runtime_outcome:" + did)
            continue
        if action == "HOLD":
            # A genuine HOLD is observable, but never proves a trade, resize
            # or submission-time no-trade. Only a trading decision can do so.
            if (not _hold_noop(event, metadata, qty)
                    or parse_ts(event["created_at"]) < parse_ts(binding["retired_at"]).replace(microsecond=0)):
                failures.append("runtime_outcome:" + did)
            else:
                row["intentional_hold"] = True
                if qty is not None:
                    row["observed_quantity"] = qty
            continue
        if (metadata.get("noop_reason") == "hold_signal"
                or event.get("action") == "hold_signal_noop"
                or (event.get("metrics") or {}).get("action") == "hold_signal_noop"):
            failures.append("runtime_outcome:" + did)
            continue
        if qty is None:
            continue
        numeric = type(qty) in (int, float) and math.isfinite(qty)
        is_fill = event["event_type"] == "paper_fill_simulated" and numeric and qty != 0
        zero_resize = (event["event_type"] == "paper_order_simulated" and numeric and qty == 0
                       and type(metadata.get("resized_quantity")) in (int, float)
                       and metadata["resized_quantity"] == 0 and metadata.get("resized_at_submission") is True)
        no_trade_reason = _submission_no_trade_reason(event, metadata)
        if (not store_for(dest_id).is_execution_completed(sid)
                or not (is_fill or zero_resize or no_trade_reason)):
            failures.append("runtime_outcome:" + did)
            continue
        if has_gap or len(failures) > initial_failures or len(waiting) > initial_waiting:
            row["observed_quantity"] = qty
            continue
        row.update(journey_id=journey["journey_id"], retired_artifact_version=binding["artifact_version"],
                   price=fill["price"], quantity=qty)
        if no_trade_reason is not None:
            row["no_trade_reason"] = no_trade_reason
        proven += 1
    code = 1 if failures else 77 if not retired or not proven or waiting else 0
    return {"exit_code": code, "status": "failed" if code == 1 else "skipped" if code == 77 else "passed",
            "decisions": rows, "failures": failures, "waiting": waiting,
            "retired_bindings": [b["binding_id"] for b in retired]}


def retirement_acceptance_main():
    """Run after deployment in the producer environment with existing read authority.

    ACCEPTANCE_RETIREMENTS_SINCE is the actual deployment switch timestamp.
    Discover worker ports via the paper fleet leader's GET /api/fleet/state.
    """
    required = ("SIGNAL_STORE_URL", "PANTHEON_RUNTIME_MANAGER_URL", "ACCEPTANCE_RETIREMENTS_SINCE")
    if any(not os.getenv(key) for key in required):
        print(json.dumps({"exit_code": 77, "status": "skipped", "waiting": ["missing_read_configuration"]}))
        return 77
    try:
        now = datetime.now(timezone.utc)
        bindings = fetch_eligible_paper_bindings(os.environ["PANTHEON_RUNTIME_MANAGER_URL"],
            raise_on_error=True, now_iso=now.isoformat(), require_retired_complete=True)
        report = retirement_acceptance_report(bindings, _redis_store_factory(os.environ["SIGNAL_STORE_URL"]),
            _retirement_runtime, now=now, since=parse_ts(os.environ["ACCEPTANCE_RETIREMENTS_SINCE"]),
            history=_retirement_history if os.getenv("TELEMETRY_DB_DSN") else None)
    except Exception as exc:
        report = {"exit_code": 1, "status": "failed", "failure": type(exc).__name__}
    print(json.dumps(report, sort_keys=True))
    return report["exit_code"]


def parse_bindings_env(raw: str) -> list[BindingRef]:
    """Parse ``PANTHEON_PAPER_PRODUCER_BINDINGS`` JSON into BindingRefs.

    Expected: ``[{"binding_id": "...", "strategy_id": "...", "symbol": "AAPL.US"}, ...]``
    ``symbol`` is optional (defaults to the BindingRef default).
    """
    import json

    if not raw or not raw.strip():
        return []
    items = json.loads(raw)
    if not isinstance(items, list):
        raise ValueError("PANTHEON_PAPER_PRODUCER_BINDINGS must be a JSON list")
    bindings: list[BindingRef] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError("each binding entry must be an object")
        binding_id = str(item["binding_id"]).strip()
        strategy_id = str(item["strategy_id"]).strip()
        if not binding_id or not strategy_id:
            raise ValueError("binding_id and strategy_id are required")
        symbol = str(item.get("symbol") or "AAPL.US").strip()
        bindings.append(BindingRef(binding_id=binding_id, strategy_id=strategy_id, symbol=symbol))
    return bindings


def _redis_store_factory(signal_store_url: str):
    """Return a store_for that builds a binding-scoped redis pending store."""
    from services.execution.lean_runtime.pending_signal_store import (
        RedisPendingSignalStore,
        binding_queue_key,
    )

    def store_for(binding_or_id: Any):
        if isinstance(binding_or_id, str):
            bid = binding_or_id
        else:
            bid = getattr(binding_or_id, "binding_id", "")
            if not bid and isinstance(binding_or_id, dict):
                bid = binding_or_id.get("binding_id", "")
        return RedisPendingSignalStore(
            signal_store_url, queue_key=binding_queue_key(bid)
        )

    return store_for


def _env_flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _require_paper_only_configuration() -> None:
    unsafe = [
        name
        for name in (
            "PANTHEON_LIVE_BROKER_ENABLED",
            "PANTHEON_CANARY_EXECUTION_ENABLED",
        )
        if _env_flag(name)
    ]
    if unsafe:
        raise RuntimeError(
            "paper-signal-producer refuses live/canary execution flags: "
            + ", ".join(unsafe)
        )


def _runner_strategy() -> Any:
    """Resolve the deployable strategy profile without a hard-coded signal path."""

    profile = os.getenv("PAPER_SIGNAL_STRATEGY", "artifact").strip().lower()
    if profile in {"artifact", "current-artifact", "current_artifact"}:
        return CurrentArtifactStrategy(
            expression_inputs=build_production_expression_inputs()
        )
    if profile == "smoke":
        return BoundedPaperStrategy()
    raise ValueError(
        "PAPER_SIGNAL_STRATEGY must be 'artifact' (default) or explicit 'smoke'; "
        f"got {profile!r}."
    )


def expression_startup_report(
    provider: Any, *, layer_on: bool
) -> tuple[str, str | None]:
    """One startup log line and the degraded reason for a missing capital reader.

    Names only whether each reader was configured; never a credential or URL.
    The reason is ``None`` unless the expression layer is on and the capital
    reader is absent, in which case every decision would be budget_unavailable.
    """

    capital = bool(getattr(provider, "capital_reader_configured", False))
    ledger = bool(getattr(provider, "ledger_reader_configured", False))
    line = (
        "expression layer %s; capital reader %s; ledger reader %s"
        % (
            "on" if layer_on else "off",
            "configured" if capital else "not configured",
            "configured" if ledger else "not configured",
        )
    )
    reason = None
    if layer_on and not capital:
        reason = (
            "capital_pool: capital reader is not configured; "
            "expression decisions will be budget_unavailable"
        )
    return line, reason


def healthcheck() -> int:
    """Validate a recent completed paper-only producer loop iteration."""

    return check_worker_health(
        health_file=os.getenv("PAPER_PRODUCER_HEALTH_FILE", ""),
        interval_seconds=max(
            1,
            int(float(os.getenv("PAPER_PRODUCER_INTERVAL_SECONDS", "60"))),
        ),
        worker_name=_WORKER_NAME,
        expected={
            "execution_mode": "paper",
            "live_capital_enabled": False,
            "live_order_submission_enabled": False,
        },
    )


class _TickDeadlineExceeded(BaseException):
    """Bypass dependency Exception handlers so the entire tick unwinds once."""


@contextmanager
def _tick_deadline(seconds: float):
    # The deployed Linux runner owns the main thread and has no other alarm.
    # No background work survives the boundary or writes after the heartbeat.
    def expired(_signum, _frame):
        raise _TickDeadlineExceeded("tick_deadline_exceeded")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _tick_budget(interval: float) -> float:
    # Sleep + tick stays below the existing health TTL (180s at hosted 60s).
    return min(60.0, (max(60, int(interval) * 3) - interval) / 2)


def _update_producer_health(
    health: dict[str, Any], producer: PaperSignalProducer, bindings: Sequence[Any],
    now_iso: str, startup_gap: str | None, tick_error: str | None = None,
) -> None:
    """Separate completed-loop liveness from binding/dependency functionality."""
    diagnostic_bindings = bindings if tick_error in (None, "tick_deadline_exceeded") else []
    by_id = {b["binding_id"]: b for b in map(_binding_dict_from_obj, diagnostic_bindings)
             if b.get("binding_id")}
    degraded, retired = {}, {}
    now = parse_ts(now_iso)
    # A failed tick cannot present the previous (or partial) tick's diagnostics.
    for bid, reason in ({} if tick_error else producer.degraded_bindings).items():
        binding = by_id.get(bid)
        if binding is None:
            continue
        if binding.get("status") == "retired":
            if _recently_retired_paper_binding(binding, now):
                retired[bid] = reason
        else:
            degraded[bid] = reason
    if tick_error == "tick_deadline_exceeded":
        # Discovery may not have returned; its snapshot identifies unvisited work.
        unfinished = producer.unfinished_bindings
        for bid in unfinished:
            if bid in by_id and by_id[bid].get("status") != "retired":
                degraded[bid] = "tick_deadline_exceeded"
    waits = [] if tick_error else sorted(producer.settlement_waits, key=lambda w: (w["binding_id"], w["decision_id"]))
    previous_waits = health.get("settlement_waits", [])
    if previous_waits != waits:
        log.info("paper_signal_producer settlement_waits changed: previous=%s current=%s", previous_waits, waits)
    health.update(degraded_bindings=degraded, retired_binding_issues=retired, settlement_waits=waits)
    health["degraded_binding_count"] = len(degraded)
    health["active_binding_count"] = 0 if tick_error else sum(b.get("status") != "retired" for b in by_id.values())
    reasons = {**degraded}
    if tick_error or startup_gap:
        reasons["tick"] = tick_error or startup_gap
    health["functional_status"] = "degraded" if reasons else "ok"
    health["functional_reasons"] = reasons
    health["functional_degraded_since"] = (health.get("functional_degraded_since") or now_iso) if reasons else None
    previous_tick_error = health.get("tick_error")
    if previous_tick_error != tick_error:
        if tick_error:
            log.warning("paper_signal_producer tick failed: %s", tick_error)
        elif previous_tick_error:
            log.info("paper_signal_producer tick failure cleared: %s", previous_tick_error)
    health["tick_error"] = tick_error
    health["status"] = "degraded" if startup_gap else "ok"
    reason = tick_error or "; ".join(f"{bid}: {reason}" for bid, reason in sorted(degraded.items())) or startup_gap
    health["last_failure_reason"] = reason
    health["last_failure_at" if reason else "last_success_at"] = now_iso


def main() -> int:  # pragma: no cover
    import time
    from datetime import datetime, timezone

    logging.basicConfig(level=logging.INFO)
    _require_paper_only_configuration()
    signal_store_url = os.getenv("SIGNAL_STORE_URL", "").strip()
    if not signal_store_url:
        raise SystemExit("SIGNAL_STORE_URL is required (redis://signal-store:6379)")

    runtime_manager_url = os.getenv("PANTHEON_RUNTIME_MANAGER_URL", "").strip()
    runtime_manager_auth = resolve_runtime_manager_auth()

    interval = float(os.getenv("PAPER_PRODUCER_INTERVAL_SECONDS", "60"))
    max_ticks = int(os.getenv("PAPER_PRODUCER_MAX_TICKS", "0"))
    if interval <= 0:
        raise ValueError("PAPER_PRODUCER_INTERVAL_SECONDS must be > 0")
    if max_ticks < 0:
        raise ValueError("PAPER_PRODUCER_MAX_TICKS must be >= 0")
    health_file = os.getenv("PAPER_PRODUCER_HEALTH_FILE", "").strip()
    strategy = _runner_strategy()
    store_for = _redis_store_factory(signal_store_url)
    producer = PaperSignalProducer(store_for=store_for, strategy=strategy)
    # AGORA-PAPER-INTENT-EXECUTION-20261127: trader-confirmed Agora paper
    # intents are consumed in this same cycle (no new service).
    from services.execution.lean_runtime.agora_paper_intent_consumer import (
        consumer_status_from_env,
    )

    agora_intents, agora_intent_status = consumer_status_from_env(store_for)
    log.info(
        "agora paper intent consumer state=%s reason=%s",
        agora_intent_status["state"], agora_intent_status.get("reason", "none"),
    )
    log.info("paper_signal_producer started; interval=%.0fs", interval)
    startup_line, startup_gap = expression_startup_report(
        getattr(strategy, "_expression_inputs", None),
        layer_on=expression_layer_enabled(),
    )
    log.info(startup_line)
    health: dict[str, Any] = {
        "worker_name": _WORKER_NAME,
        "status": "starting",
        "ticks": 0,
        "last_tick_at": None,
        "last_success_at": None,
        "last_failure_at": None,
        "last_failure_reason": None,
        "active_binding_count": 0,
        "enqueued_signal_count": 0,
        "degraded_binding_count": 0,
        "degraded_bindings": {},
        "retired_binding_issues": {},
        "settlement_waits": [],
        "functional_status": "starting",
        "functional_reasons": {},
        "functional_degraded_since": None,
        "execution_mode": "paper",
        "live_capital_enabled": False,
        "live_order_submission_enabled": False,
        "agora_paper_intents": None,
        # Readable consumer state; not_configured never degrades the producer.
        "agora_paper_intent_consumer": agora_intent_status,
    }
    if startup_gap:
        health["status"] = "degraded"
        health["last_failure_reason"] = startup_gap
    write_health(health_file, health)

    tick = 0
    while True:
        tick += 1
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        bindings = []
        discovery_snapshot = []
        producer.unfinished_bindings = set()
        tick_error = None
        health["enqueued_signal_count"] = 0
        try:
            with _tick_deadline(_tick_budget(interval)):
                # Dynamic active binding resolution
                if runtime_manager_url:
                    bindings = fetch_eligible_paper_bindings(
                        runtime_manager_url,
                        runtime_manager_auth,
                        raise_on_error=True,
                        discovery_snapshot=discovery_snapshot,
                    )
                    log.info(
                        "Discovered %d paper bindings for production or retired pending expiry",
                        len(bindings),
                    )
                else:
                    raw_bindings = os.getenv("PANTHEON_PAPER_PRODUCER_BINDINGS", "")
                    if raw_bindings:
                        bindings = parse_bindings_env(raw_bindings)
                        log.info(
                            "Discovered %d bindings from "
                            "PANTHEON_PAPER_PRODUCER_BINDINGS env",
                            len(bindings),
                        )

                counts = producer.tick(bindings, now_iso)
                if agora_intents is not None:
                    try:
                        health["agora_paper_intents"] = agora_intents.consume(
                            [b for b in bindings if _binding_dict_from_obj(b).get("status") != "retired"], now_iso,
                        )
                    except Exception as exc:  # noqa: BLE001 - never stop strategy production
                        log.warning("agora paper intent consumer failed: %s", exc)
                        health["agora_paper_intents"] = {"errors": 1}
                health["enqueued_signal_count"] = sum(counts.values())
        except (Exception, _TickDeadlineExceeded) as exc:
            tick_error = str(exc) or type(exc).__name__
            if isinstance(exc, _TickDeadlineExceeded) and not bindings:
                producer.unfinished_bindings = {
                    _binding_dict_from_obj(b)["binding_id"] for b in discovery_snapshot
                    if _binding_dict_from_obj(b).get("binding_id")
                }
            if isinstance(exc, _TickDeadlineExceeded):
                for bid in producer.unfinished_bindings:
                    producer._set_binding_failure(bid, tick_error)
        # Heartbeat records completion, including handled dependency failures.
        completed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _update_producer_health(health, producer, bindings or discovery_snapshot,
                                completed_at, startup_gap, tick_error)
        health["ticks"] = tick
        health["last_tick_at"] = completed_at
        write_health(health_file, health)

        if max_ticks and tick >= max_ticks:
            return 0
        time.sleep(interval)


if __name__ == "__main__":  # pragma: no cover
    if sys.argv[1:] == ["retirement-acceptance"]:
        raise SystemExit(retirement_acceptance_main())
    if sys.argv[1:] == ["healthcheck"]:
        raise SystemExit(healthcheck())
    if sys.argv[1:]:
        print(
            "usage: python -m services.execution.lean_runtime."
            "paper_signal_producer [healthcheck|retirement-acceptance]",
            file=sys.stderr,
        )
        raise SystemExit(2)
    raise SystemExit(main())
