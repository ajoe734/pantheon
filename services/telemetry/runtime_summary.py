"""Runtime status projection derived from accepted telemetry events."""

from __future__ import annotations

import atexit
import json
import logging
import math
import os
import threading
import time
import uuid
import weakref
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from services.execution.lean_runtime.performance_telemetry import (
    is_portfolio_mark_fresh,
    quarter_equity_observation,
)
from services.execution.market_snapshot_admission import is_taiwan_symbol
from services.telemetry import pool_risk_snapshot as _pool_risk_snapshot


log = logging.getLogger(__name__)

RUNTIME_RETIRED_EVENT_TYPE = "runtime_retired"
_MAX_PENDING_COST_FILLS = 64
_MAX_BOOK_FILL_LOG = 5000
_MAX_CORPORATE_ACTION_LOG = 256
PERSONA_INSTRUMENT_COUNTERFACTUAL_EVENT_TYPE = "persona_instrument_counterfactual"
_MAX_INSTRUMENT_COUNTERFACTUAL_ROWS = 512
_COUNTERFACTUAL_ROW_FIELDS = (
    "decision_id",
    "instrument_id",
    "kind",
    "underlying",
    "view_direction",
    "chosen",
    "units",
    "multiplier",
    "entry",
    "mark",
    "pnl_cf",
    "costs",
    "margin_use",
    "underlying_entry",
    "underlying_mark",
)

# Events whose metadata carries performance_telemetry / member_virtual_books.
# "heartbeat" is kept so rows written by the previous release stay readable.
_STATE_CARRIER_EVENT_TYPES = frozenset({"heartbeat", "runtime_state_snapshot"})

_LIFECYCLE_IDENTITY_EVENT_TYPES = frozenset(
    {
        "signal_generation",
        "trade_decision",
        "risk_evaluation",
        "paper_order_simulated",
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
        "paper_corporate_action_adjusted",
        "reconciliation_completed",
        "reconciliation_failed",
    }
)
_DEFAULT_RECENT_LIFECYCLE_EVENT_LIMIT = 512
_PAPER_ACCOUNT_SERIES_KEYS = ("quarter_equity_observations", "order_execution_observations")
# Recovery failures worth reading again (the first four match the paper
# runtime's adoption retry). Every other reason keeps one attempt per binding.
_PAPER_ACCOUNT_TRANSIENT_REASONS = frozenset({
    "paper_account_durable_history_read_failed", "paper_account_durable_history_unavailable",
    "paper_account_history_deadline", "paper_account_history_page_timeout",
    "paper_account_history_owner_unavailable",
})

_LEDGER_BOOK_KEYS = (
    "initial_cash", "cash", "fill_count", "ledger_revision", "realized_pnl", "total_costs",
    "positions", "binding_lineage", "turnover_by_session", "unavailable_reason",
)


# --- RC4 WP4.4 step 3b-1: facts that no longer need the telemetry recompute ---------------------
_LABEL_MAP_LIMIT = 200  # rows kept per label map, the same bound as the published book rows
_COUNTED_FILL_IDS_LIMIT = 1000  # event ids kept; the ledger sequence is covered by a watermark instead
_COUNTED_FILL_WINDOW = 65536  # sequence numbers tracked exactly above the first gap (one bit each, 8 KiB)
_BINDING_SWITCH_KEY = "_binding_switch"
_BINDING_SWITCH_HEARTBEATS = 4  # distinct accepted heartbeats of the new binding before the wait is shown
_BOOK_UNSAVED_CODE = "paper_ledger_book_unsaved"
_SWITCH_AWAITING_REASON = "ledger_book_awaiting_after_binding_switch"
_SWITCH_BOUND_REASON = "ledger_book_pending_after_binding_switch"
_LABEL_MAP_KEYS = ("_currency_by_symbol", "_broker_by_symbol", "_decision_by_key", "_instrument_by_key")
_LABEL_SPILL_KEY = "_label_spill"  # labels over the bound while open rows are not certain
_PRE_BOOK_OPEN_QTY_KEY = "_pre_book_open_qty"  # net open qty from counted fills before the first usable book
_FILL_VALIDATION_ERRORS = frozenset({
    "paper_account_fill_account_mismatch",
    "paper_account_projection_pending_limit",
    "paper_account_committed_fill_sequence_gap",
})
_PAPER_ACCOUNT_IDENTITY_KEYS = ("tenant_id", "runtime_id", "capital_pool_id", "deployment_mode")
# What a proven same-account replacement keeps without the history recovery.
_ACCOUNT_CARRY_KEYS = (
    *_PAPER_ACCOUNT_SERIES_KEYS, "ledger_book", *_LABEL_MAP_KEYS,
    "executed_trade_count", "total_trades", "ledger_fill_count", "last_fill", "initial_cash",
    "_counted_fill_ids", "_counted_fill_through", "_counted_fill_ahead", "_fills_since_book",
    _LABEL_SPILL_KEY, _PRE_BOOK_OPEN_QTY_KEY,
)


def _fill_paper_account_mismatch(current: dict[str, Any], raw_account: Any) -> bool:
    """Validate explicit fill paper_account metadata even before _paper_account is recovered."""
    stored = current.get("ledger_book")
    book_account = stored.get("paper_account") if isinstance(stored, dict) else None
    if isinstance(book_account, dict):
        return raw_account != book_account
    if current.get("deployment_stage") == "paper":
        if not isinstance(raw_account, dict) or set(raw_account) != set(_PAPER_ACCOUNT_IDENTITY_KEYS):
            return True
        if raw_account.get("deployment_mode") != "paper":
            return True
        for key in ("tenant_id", "runtime_id", "capital_pool_id"):
            val = raw_account.get(key)
            if not isinstance(val, str) or not val:
                return True
            if current.get(key) and val != current[key]:
                return True
    return False


def _facts_kind(facts: Any) -> str:
    """``book`` (a published revision), ``unsaved`` (nothing saved yet), ``refusal`` or ``none``."""
    if not isinstance(facts, dict) or "ledger_revision" not in facts:
        return "none"
    revision = facts.get("ledger_revision")
    if isinstance(revision, int) and not isinstance(revision, bool):
        return "book"
    code = facts.get("unavailable_reason")
    if not isinstance(code, str) or not code:
        return "none"
    return "unsaved" if code == _BOOK_UNSAVED_CODE else "refusal"


def _book_lists_positions(state: dict[str, Any]) -> bool:
    stored = state.get("ledger_book")
    return isinstance(stored, dict) and isinstance(
        (stored.get("account_facts") or {}).get("positions"), list
    )


def _label_map_with_spill(current: dict[str, Any], name: str) -> dict[str, Any]:
    live = current.get(name)
    live = live if isinstance(live, dict) else {}
    spill = current.get(_LABEL_SPILL_KEY)
    staged = spill.get(name) if isinstance(spill, dict) else None
    if isinstance(staged, dict) and staged:
        return {**staged, **live}
    return live


def _update_pre_book_open_qty(current: dict[str, Any], key: str, quantity: float) -> None:
    open_qty = dict(current.get(_PRE_BOOK_OPEN_QTY_KEY) or {})
    updated = float(open_qty.pop(key, 0.0)) + quantity
    if abs(updated) > 1e-9:
        open_qty[key] = updated
        if len(open_qty) > _LABEL_MAP_LIMIT * 2:
            open_qty = dict(list(open_qty.items())[-(_LABEL_MAP_LIMIT * 2):])
    if open_qty:
        current[_PRE_BOOK_OPEN_QTY_KEY] = open_qty
    else:
        current.pop(_PRE_BOOK_OPEN_QTY_KEY, None)


def _bound_label_maps(state: dict[str, Any], keep: dict[str, int]) -> None:
    """At most _LABEL_MAP_LIMIT rows per label map: the oldest rows that are not open leave first.

    ``keep`` ranks the open rows: the published book's outrank a key only the recompute still shows open,
    which can be a stale phantom after a rollover. The knowledge is not final before a usable book lists
    positions (no book or over its row limit), while the stored book lags counted fills, while a ledger fill
    is missing (a buy can arrive before the sell it followed), or when a row the book still shows open has
    to leave: the book holds at most as many rows as a map, so it predates a close (an expiry settlement
    closes a future without a fill). The rows that leave are then staged, at most _LABEL_MAP_LIMIT per
    map, and ranked again on every event until none of these holds.
    """
    spill = state.pop(_LABEL_SPILL_KEY, None) or {}
    lists_positions = _book_lists_positions(state)
    if lists_positions:
        state.pop(_PRE_BOOK_OPEN_QTY_KEY, None)
    rows_unlisted = not lists_positions
    facts = ((state.get("ledger_book") or {}).get("account_facts") or {}) if lists_positions else {}
    book_behind = (
        lists_positions
        and int(state.get("_counted_fill_through") or 0) > int(facts.get("fill_count") or 0)
    )
    staged: dict[str, Any] = {}
    for name in _LABEL_MAP_KEYS:
        live = state.get(name)
        if not isinstance(live, dict) or (name not in spill and len(live) <= _LABEL_MAP_LIMIT):
            continue
        rows = {**{k: v for k, v in (spill.get(name) or {}).items() if k not in live}, **live}
        victims = sorted(rows, key=lambda k: keep.get(k, 0))  # stable: oldest first per rank
        out = {k: rows.pop(k) for k in victims[: max(len(rows) - _LABEL_MAP_LIMIT, 0)]}
        state[name] = rows
        if out and (rows_unlisted or book_behind or _fill_bits(state) or any(keep.get(k) == 2 for k in out)):
            staged[name] = dict(list(out.items())[-_LABEL_MAP_LIMIT:])
    if staged:
        state[_LABEL_SPILL_KEY] = staged


def _open_label_keys(current: dict[str, Any]) -> dict[str, int]:
    """Keys of the rows that are open now, ranked: 2 open on the published book, 1 only on the recompute.

    A snapshot can coalesce several fills, so the book's quantities are first moved by the fills newer
    than it (``_fills_since_book``): a row sold since is closed, a row bought since is open. Before a
    book lists open rows, counted pre-book open quantities (``_pre_book_open_qty``) also rank 2.
    """
    keys = {k: 1 for k, qty in (current.get("_positions_by_symbol") or {}).items() if qty}
    stored = current.get("ledger_book")
    facts = (stored or {}).get("account_facts") or {} if isinstance(stored, dict) else {}
    rows = facts.get("positions")
    if not isinstance(rows, list):
        pre = current.get(_PRE_BOOK_OPEN_QTY_KEY)
        if isinstance(pre, dict):
            for key, quantity in pre.items():
                if abs(float(quantity)) > 1e-9:
                    keys[key] = 2
        return keys
    open_qty = _book_row_quantities(rows)
    for count, key, quantity in current.get("_fills_since_book") or []:
        if count > int(facts.get("fill_count") or 0):
            open_qty[key] = open_qty.get(key, 0.0) + quantity
    for key, quantity in open_qty.items():
        if abs(quantity) > 1e-9:
            keys[key] = 2
        else:
            keys.pop(key, None)
    return keys


def _book_row_quantities(rows: Any) -> dict[str, float]:
    out: dict[str, float] = {}
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and row.get("quantity"):
            key = row.get("instrument_id") if row.get("kind") == "stock_future" and row.get("instrument_id") \
                else row.get("symbol")
            if key:
                out[key] = out.get(key, 0.0) + float(row["quantity"])
    return out


def _newest_put(mapping: Any, key: Any, value: Any) -> dict[str, Any]:
    """Copy of a label map with ``key`` newest; _bound_label_maps applies the bound after the event."""
    out = dict(mapping) if isinstance(mapping, dict) else {}
    out.pop(key, None)
    out[key] = value
    return out


def _merge_account_facts(older: dict[str, Any], newer: dict[str, Any]) -> dict[str, Any]:
    """``older`` (held across a pending switch) plus ``newer`` (the new binding's own): never double counted."""
    merged = dict(older)
    for key in _PAPER_ACCOUNT_SERIES_KEYS:
        rows = list(older.get(key) or [])
        rows.extend(row for row in (newer.get(key) or []) if row not in rows)
        if rows:
            merged[key] = rows
    for key in _LABEL_MAP_KEYS:
        if isinstance(older.get(key), dict) or isinstance(newer.get(key), dict):
            merged[key] = {**(older.get(key) or {}), **(newer.get(key) or {})}
    spills = [side.get(_LABEL_SPILL_KEY) or {} for side in (older, newer)]
    if any(spills):
        merged[_LABEL_SPILL_KEY] = {k: {**spills[0].get(k, {}), **spills[1].get(k, {})} for k in _LABEL_MAP_KEYS}
    if isinstance(older.get(_PRE_BOOK_OPEN_QTY_KEY), dict) or isinstance(newer.get(_PRE_BOOK_OPEN_QTY_KEY), dict):
        pre: dict[str, float] = {}
        for side in (older, newer):
            for key, qty in (side.get(_PRE_BOOK_OPEN_QTY_KEY) or {}).items():
                updated = float(pre.pop(key, 0.0)) + float(qty)
                if abs(updated) > 1e-9:
                    pre[key] = updated
        if pre:
            if len(pre) > _LABEL_MAP_LIMIT * 2:
                pre = dict(list(pre.items())[-(_LABEL_MAP_LIMIT * 2):])
            merged[_PRE_BOOK_OPEN_QTY_KEY] = pre
        else:
            merged.pop(_PRE_BOOK_OPEN_QTY_KEY, None)
    since = [*(older.get("_fills_since_book") or [])]
    since.extend(row for row in (newer.get("_fills_since_book") or []) if row not in since)
    if since:
        merged["_fills_since_book"] = since[-_COUNTED_FILL_IDS_LIMIT:]
    old_ids, new_ids = list(older.get("_counted_fill_ids") or []), list(newer.get("_counted_fill_ids") or [])
    overlap = len(set(old_ids) & set(new_ids))
    through = max(int(older.get("_counted_fill_through") or 0), int(newer.get("_counted_fill_through") or 0))
    bits = 0
    for side in (older, newer):
        bits |= _fill_bits(side) >> (through - int(side.get("_counted_fill_through") or 0))
    through, bits = _advance_fill_sequence(through, bits)
    if through or bits:
        merged["_counted_fill_through"], merged["_counted_fill_ahead"] = through, format(bits, "x")
    if "executed_trade_count" in older or "executed_trade_count" in newer:
        merged["executed_trade_count"] = max(
            int(older.get("executed_trade_count") or 0) + int(newer.get("executed_trade_count") or 0) - overlap, 0)
    for key in ("total_trades", "ledger_fill_count"):
        if key in older or key in newer:
            merged[key] = max(int(older.get(key) or 0), int(newer.get(key) or 0))
    if old_ids or new_ids:
        merged["_counted_fill_ids"] = [*old_ids, *(i for i in new_ids if i not in old_ids)][-_COUNTED_FILL_IDS_LIMIT:]
    fills = [f for f in (older.get("last_fill"), newer.get("last_fill")) if isinstance(f, dict)]
    if fills:
        merged["last_fill"] = max(fills, key=lambda f: (_parse_rfc3339(f.get("at")) or datetime.min.replace(tzinfo=timezone.utc)))
    if newer.get("initial_cash") is not None:
        merged["initial_cash"] = newer["initial_cash"]
    return merged


def _fill_bits(state: dict[str, Any]) -> int:
    """Bit ``i`` set: ledger fill ``_counted_fill_through + 1 + i`` is counted (stored as hex)."""
    return int(state.get("_counted_fill_ahead") or "0", 16)


def _advance_fill_sequence(through: int, bits: int) -> tuple[int, int]:
    """Move the watermark over the counted run that now touches it; a missing number is never skipped."""
    run = (~bits & (bits + 1)).bit_length() - 1
    return through + run, bits >> run


def _keep_proven_labels(current: dict[str, Any], kept: dict[str, Any]) -> None:
    """The history recovery rebuilds the label maps from fill events alone. A label it cannot supply
    (a reason_code that only the trade_decision carried, a row it has no fill for) is not dropped."""
    for key, before in kept.items():
        if not isinstance(before, dict):
            continue
        merged = dict(before)
        for row, value in (current.get(key) or {}).items():
            old = merged.get(row)
            if (key == "_decision_by_key" and isinstance(old, dict)
                    and old.get("decision_id") == value.get("decision_id")):
                value = {**old, **value}
            merged[row] = value
        current[key] = merged


_LEDGER_CASH_KEYS = ("ledger_cash", "ledger_cash_fill_count", "ledger_cash_as_of")


def _sync_ledger_cash_from_book(current: dict[str, Any]) -> None:
    """With a used book, ledger_cash is the book's cash and its fill count (it includes settlement and
    corporate action cash that no fill carries). While a binding switch waits for its book there is none."""
    source = current.get("positions_source")
    if source == "ledger_book":
        stored = current.get("ledger_book") or {}
        facts = stored.get("account_facts") or {}
        cash, count = _finite_number(facts.get("cash")), facts.get("fill_count")
        if cash is not None and isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            if (
                current.get("ledger_cash") != cash
                or isinstance(current.get("ledger_cash_fill_count"), bool)
                or current.get("ledger_cash_fill_count") != count
                or not current.get("ledger_cash_as_of")
            ):
                current["ledger_cash_as_of"] = stored.get("event_time")  # when this cash was first seen
            current["ledger_cash"] = cash
            current["ledger_cash_fill_count"] = count
            return
    elif not (source == "ledger_book_unavailable" and isinstance(current.get(_BINDING_SWITCH_KEY), dict)):
        return
    for key in _LEDGER_CASH_KEYS:
        current.pop(key, None)


def _switch_unavailable_reason(switch: dict[str, Any]) -> str:
    """A refusal is shown at once; otherwise awaiting, and the bound reason after four distinct heartbeats."""
    if switch.get("refusal"):
        return str(switch["refusal"])
    if len(switch.get("heartbeat_ids") or []) >= _BINDING_SWITCH_HEARTBEATS:
        return _SWITCH_BOUND_REASON
    return _SWITCH_AWAITING_REASON


def _later_than(a: Any, b: Any) -> bool:
    pa, pb = _parse_rfc3339(a), _parse_rfc3339(b)
    return pa > pb if pa is not None and pb is not None else str(a) > str(b)


def _book_is_newer(candidate: dict[str, Any], stored: dict[str, Any], *, cross_summary: bool = False) -> bool:
    """Order publications within a binding or its proven forward lineage."""
    binding, previous = candidate.get("binding_id"), stored.get("binding_id")
    if not binding or not previous:
        return False
    if binding != previous:
        lineage = (candidate.get("account_facts") or {}).get("binding_lineage")
        if not isinstance(lineage, (list, tuple)) or not lineage or lineage[-1] != binding or previous not in lineage:
            return False
    account, prior = candidate.get("paper_account"), stored.get("paper_account")
    if account and prior:
        # A forward lineage can span runtime summaries, never tenants or pools.
        for key in _PAPER_ACCOUNT_IDENTITY_KEYS:
            if key == "runtime_id" and cross_summary:
                continue
            if account.get(key) != prior.get(key):
                return False
    revision, old_revision = candidate.get("revision"), stored.get("revision")
    if type(revision) is not int or type(old_revision) is not int:
        return False
    if revision != old_revision:
        return revision > old_revision
    return _later_than(candidate.get("event_time"), stored.get("event_time"))


def _store_ledger_book(current: dict[str, Any], facts: dict[str, Any], *, event_time: str,
                       binding_id: str, paper_account: Any = None) -> None:
    """Keep the latest book and any refusal still newer than its publication."""
    if "ledger_revision" not in facts:
        return  # an older runtime that publishes no book
    revision = facts.get("ledger_revision")
    stored = current.get("ledger_book")
    if not isinstance(stored, dict):
        stored = None
    if isinstance(revision, bool) or not isinstance(revision, int):
        code = facts.get("unavailable_reason")
        if stored is None or not isinstance(code, str) or not code:
            return
        refused = stored.get("refusal")
        if _later_than(event_time, stored.get("event_time")) and (
            not isinstance(refused, dict) or _later_than(event_time, refused.get("at"))
        ):
            current["ledger_book"] = {**stored, "refusal": {"code": code, "at": event_time}}
        return
    candidate = {
        "revision": revision,
        "event_time": event_time,
        "binding_id": binding_id,
        "paper_account": paper_account,
        "account_facts": {key: facts.get(key) for key in _LEDGER_BOOK_KEYS},
        "refusal": None,
    }
    if stored is not None:
        if not _book_is_newer(candidate, stored):
            return
        refused = stored.get("refusal")
        if isinstance(refused, dict) and _later_than(refused.get("at"), event_time):
            candidate["refusal"] = refused
    current["ledger_book"] = candidate


_PAPER_ACCOUNT_RETRY_FIRST_SECONDS = 60.0
_PAPER_ACCOUNT_RETRY_MAX_SECONDS = 900.0
# Account facts only. Quotes, health, lifecycle identity and binding-scoped
# policy/metrics must still be replaced by the successor's own observations.
# The two account series are handled separately on a verified forward only.
_PAPER_ACCOUNT_BOOK_KEYS = (
    "executed_trade_count", "total_trades", "ledger_fill_count", "initial_cash",
    "ledger_cash", "ledger_cash_fill_count", "ledger_cash_as_of", "last_fill",
    "_positions_by_symbol", "_cost_by_symbol", "_cost_applied_fill_count",
    "_currency_by_symbol", "_broker_by_symbol", "_instrument_by_key", "_decision_by_key",
    "_paper_account", "_paper_account_lineage", "_paper_account_replayed_event_ids",
    "_paper_account_fill_watermark", "_paper_account_pending_fill_counts",
    "_paper_account_recovery_error", "_paper_account_recovery_error_class",
    "_applied_corporate_action_ids", "_counted_fill_ids", "_counted_fill_through", "_counted_fill_ahead",
    "_book_fill_log", "_book_fill_log_complete", "_corporate_action_log",
    "_futures_settlement_log", "_corporate_action_order_error",
)
_LIFECYCLE_IDENTITY_FIELDS = (
    "event_id",
    "event_type",
    "created_at",
    "tenant_id",
    "environment",
    "execution_mode",
    "deployment_stage",
    "binding_id",
    "runtime_id",
    "capital_pool_id",
    "artifact_id",
    "artifact_version",
    "plan_id",
    "persona_capital_binding_id",
    "trace_id",
    "journey_id",
    "signal_id",
    "run_id",
    "loop_run_id",
    "aggregate_type",
    "aggregate_id",
    "sequence_no",
    "causal_parent_id",
    "source_mode",
    "target",
    "authority_refs",
    "metadata",
    "correlation_envelope",
)
_SUMMARY_LIFECYCLE_IDENTITY_FIELDS = (
    "tenant_id",
    "environment",
    "execution_mode",
    "trace_id",
    "journey_id",
    "signal_id",
    "run_id",
    "loop_run_id",
    "aggregate_type",
    "aggregate_id",
    "sequence_no",
    "causal_parent_id",
    "source_mode",
    "authority_refs",
    "correlation_envelope",
)


def utc_now_rfc3339() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_rfc3339(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _explicit_metric_as_of(value: Any) -> Optional[str]:
    """Return a timezone-aware RFC3339 timestamp, or None when unusable.

    ``created_at`` remains the backward-compatible metric timestamp fallback.
    Explicit per-metric timestamps are only trusted when they are strings and
    carry timezone information; accepting a naive value would make freshness
    depend on the telemetry host's local timezone.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        normalized = f"{text[:-1]}+00:00" if text.endswith("Z") else text
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return text


def _strict_rfc3339(value: Any) -> tuple[Optional[str], Optional[datetime]]:
    """Return an explicitly timezone-aware timestamp and its UTC value.

    Binding rollover is an ownership decision, so unlike the display-oriented
    parser above it must not silently interpret a naive timestamp in the
    telemetry host's timezone.
    """
    if not isinstance(value, str):
        return None, None
    text = value.strip()
    if not text:
        return None, None
    try:
        normalized = f"{text[:-1]}+00:00" if text.endswith("Z") else text
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None, None
    if parsed.tzinfo is None:
        return None, None
    return text, parsed.astimezone(timezone.utc)


def _binding_effective_boundary(
    metadata: dict[str, Any],
    *,
    event_at: Optional[datetime],
) -> tuple[Optional[str], Optional[datetime], Optional[str]]:
    """Read an optional RuntimeBinding effective boundary from event metadata.

    Producers have historically emitted only ``created_at``.  Newer adapters
    may attach binding authority metadata without changing the telemetry
    envelope schema, so accept the common flat and nested representations.  A
    boundary after the event that cites it is contradictory and is not used.
    """
    candidates: list[tuple[str, Any]] = [
        ("metadata.runtime_binding_effective_at", metadata.get("runtime_binding_effective_at")),
        ("metadata.binding_effective_at", metadata.get("binding_effective_at")),
    ]
    for container_key in ("runtime_binding", "binding"):
        container = metadata.get(container_key)
        if isinstance(container, dict):
            candidates.append(
                (f"metadata.{container_key}.effective_at", container.get("effective_at"))
            )

    for source, value in candidates:
        text, parsed = _strict_rfc3339(value)
        if parsed is None:
            continue
        if event_at is not None and parsed > event_at:
            continue
        return text, parsed, source
    return None, None, None


def _finite_number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if number == number and abs(number) != float("inf") else None


def _extract_mark_ref_provenance(
    ref: dict[str, Any],
) -> tuple[
    Optional[str],
    Optional[datetime],
    Optional[dict[str, Any]],
    Optional[dict[str, Any]],
    bool,
]:
    has_malformed = False
    obs_text: Optional[str] = None
    obs_dt: Optional[datetime] = None
    if "observed_at" in ref and ref.get("observed_at") is not None:
        obs_text, obs_dt = _strict_rfc3339(ref.get("observed_at"))
        if obs_text is None or obs_dt is None:
            has_malformed = True
    lineage_obj: Optional[dict[str, Any]] = None
    if "lineage" in ref and ref.get("lineage") is not None:
        raw_lin = ref.get("lineage")
        if isinstance(raw_lin, dict) and raw_lin:
            try:
                lineage_obj = json.loads(json.dumps(raw_lin, allow_nan=False))
            except (TypeError, ValueError):
                has_malformed = True
        else:
            has_malformed = True
    calendar_obj: Optional[dict[str, Any]] = None
    if "calendar_evidence" in ref and ref.get("calendar_evidence") is not None:
        raw_cal = ref.get("calendar_evidence")
        if isinstance(raw_cal, dict) and raw_cal:
            try:
                calendar_obj = json.loads(json.dumps(raw_cal, allow_nan=False))
            except (TypeError, ValueError):
                has_malformed = True
        else:
            has_malformed = True
    return obs_text, obs_dt, lineage_obj, calendar_obj, has_malformed


def _finite_positive(value: Any) -> Optional[float]:
    number = _finite_number(value)
    return number if number is not None and number > 0.0 else None


def _fill_instrument_descriptor(
    meta: dict[str, Any], symbol: Any
) -> tuple[Any, dict[str, Any]]:
    """Return ``(position_key, descriptor)`` for one fill's metadata.

    Cash shares stay keyed by their symbol, which keeps persisted summaries and
    the 11/06 hosted holdings unchanged. A stock future is keyed by its
    ``instrument_id`` so a future and its underlying share never net together.
    The descriptor carries only what the fill itself reported.
    """
    descriptor: dict[str, Any] = {}
    instrument_id = meta.get("instrument_id")
    if isinstance(instrument_id, str) and instrument_id.strip():
        descriptor["instrument_id"] = instrument_id.strip()
    kind = meta.get("kind")
    if isinstance(kind, str) and kind.strip():
        descriptor["kind"] = kind.strip()
    multiplier = _finite_positive(meta.get("multiplier"))
    if multiplier is not None:
        descriptor["multiplier"] = multiplier
    contract_month = meta.get("contract_month")
    if isinstance(contract_month, (str, int)) and not isinstance(contract_month, bool):
        if str(contract_month).strip():
            descriptor["contract_month"] = str(contract_month).strip()
    margin = _finite_number(meta.get("initial_margin_reserved"))
    if margin is not None and margin >= 0.0:
        descriptor["margin_reserved"] = margin
    if isinstance(symbol, str) and symbol.strip():
        descriptor["symbol"] = symbol.strip()
    if descriptor.get("kind") == "stock_future" and descriptor.get("instrument_id"):
        return descriptor["instrument_id"], descriptor
    return symbol, descriptor


def _clean_text(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _trade_decision_identity(
    metadata: dict[str, Any],
) -> tuple[Optional[str], dict[str, str]]:
    """Return ``(instrument_id, {decision_id, reason_code})`` of a trade_decision.

    The paper signal producer carries the decision identity on
    ``metadata.decision_id`` and the chosen expression on
    ``metadata.expression_decision`` ({instrument_id, reason_code, units, side}).
    ``metadata.reason_code`` is accepted when the expression record has none.
    """
    expression = metadata.get("expression_decision")
    if not isinstance(expression, dict):
        expression = {}
    identity: dict[str, str] = {}
    decision_id = _clean_text(metadata.get("decision_id"))
    if decision_id:
        identity["decision_id"] = decision_id
    reason_code = _clean_text(expression.get("reason_code")) or _clean_text(
        metadata.get("reason_code")
    )
    if reason_code:
        identity["reason_code"] = reason_code
    instrument_id = _clean_text(expression.get("instrument_id")) or _clean_text(
        metadata.get("instrument_id")
    )
    return instrument_id, identity


def _round6(val: float) -> float:
    rounded = round(float(val), 6)
    return 0.0 if rounded == 0.0 else rounded


def _fill_recognized_cost(metadata: Any, *, kind: Any = None) -> Optional[float]:
    """Return the owner-recorded cost (fee + tax) of one fill, or None if unknown.

    A stock-future fill must carry finite non-negative ``fee`` and ``tax``;
    anything else is explicitly unknown, never an invented 0. A cash-share
    fill predating the futures cost schedule carries neither key and is a
    recorded zero-cost fill; a key that is present must still be valid.
    """
    meta = metadata if isinstance(metadata, dict) else {}
    parts: list[float] = []
    for key in ("fee", "tax"):
        if key not in meta:
            if kind == "stock_future":
                return None
            continue
        if meta[key] is None:
            return None
        value = _finite_number(meta[key])
        if value is None or value < 0.0:
            return None
        parts.append(value)
    return float(sum(parts))


def _entry_costs_known(entry: Optional[dict[str, Any]], kind: Any = None) -> bool:
    """Whether a per-instrument cost entry carries trustworthy recognized costs.

    An entry persisted before cost tracking has neither ``costs`` nor
    ``costs_known``. For a cash share that is the documented zero-cost shape;
    for a stock future the recorded cost is simply absent, so it stays unknown
    until startup backfill reconstructs it from retained owner fills.
    """
    if not isinstance(entry, dict):
        return True
    if "costs_known" in entry:
        return entry["costs_known"] is not False
    if "costs" in entry:
        return True
    return kind != "stock_future"


def _has_legacy_future_cost_entry(current: dict[str, Any]) -> bool:
    costs = current.get("_cost_by_symbol")
    if not isinstance(costs, dict):
        return False
    instruments = current.get("_instrument_by_key")
    instruments = instruments if isinstance(instruments, dict) else {}
    for key, entry in costs.items():
        descriptor = instruments.get(key)
        kind = descriptor.get("kind") if isinstance(descriptor, dict) else None
        if isinstance(entry, dict) and not _entry_costs_known(entry, kind):
            if "costs_known" not in entry:
                return True
    return False


def _fold_symbol_cost(
    entry: Optional[dict[str, Any]],
    fill_qty: float,
    fill_price: float,
    multiplier: float = 1.0,
    cost: Optional[float] = 0.0,
    kind: Any = None,
) -> dict[str, Any]:
    """Fold one fill and its recognized cost into the per-instrument entry.

    Cumulative ``costs`` are tracked beside the gross ``realized_pnl`` and
    ``costs_known`` turns False permanently once any fill's cost is unknown.
    """
    folded = _fold_symbol_cost_gross(entry, fill_qty, fill_price, multiplier)
    prior_known = _entry_costs_known(entry, kind)
    prior_costs = float((entry or {}).get("costs") or 0.0)
    if prior_known and cost is not None and math.isfinite(float(cost)):
        folded["costs"] = prior_costs + float(cost)
        folded["costs_known"] = True
    else:
        folded["costs"] = prior_costs
        folded["costs_known"] = False
    return folded


def _fold_symbol_cost_gross(
    entry: Optional[dict[str, Any]],
    fill_qty: float,
    fill_price: float,
    multiplier: float = 1.0,
) -> dict[str, Any]:
    """Fold one instrument fill into unrounded moving-average cost and realized PnL.

    ``average_price`` is the cost per unit (a share or a contract). Realized PnL
    is expressed in currency, so it is scaled by ``multiplier`` (1.0 for a cash
    share, the contract multiplier for a stock future).
    """
    old_qty = float((entry or {}).get("quantity") or 0.0)
    raw_old_avg = (entry or {}).get("average_price")
    old_avg = (
        float(raw_old_avg)
        if isinstance(raw_old_avg, (int, float)) and not isinstance(raw_old_avg, bool)
        else None
    )
    realized = float((entry or {}).get("realized_pnl") or 0.0)
    qty = float(fill_qty)
    price = float(fill_price)
    mult = float(multiplier)

    if abs(old_qty) <= 1e-12 or old_avg is None:
        new_qty = qty
        new_avg: Optional[float] = price if abs(new_qty) > 1e-12 else None
        return {
            "quantity": new_qty,
            "average_price": new_avg,
            "realized_pnl": realized,
        }

    if (old_qty > 0.0 and qty > 0.0) or (old_qty < 0.0 and qty < 0.0):
        new_qty = old_qty + qty
        new_avg = (abs(old_qty) * old_avg + abs(qty) * price) / abs(new_qty)
        return {
            "quantity": new_qty,
            "average_price": new_avg,
            "realized_pnl": realized,
        }

    position_sign = 1.0 if old_qty > 0.0 else -1.0
    closed_quantity = min(abs(old_qty), abs(qty))
    new_realized = realized + closed_quantity * mult * (price - old_avg) * position_sign
    raw_new_qty = old_qty + qty
    if abs(raw_new_qty) <= 1e-12 or abs(qty) == abs(old_qty):
        return {
            "quantity": 0.0,
            "average_price": None,
            "realized_pnl": new_realized,
        }
    if abs(qty) < abs(old_qty):
        return {
            "quantity": raw_new_qty,
            "average_price": old_avg,
            "realized_pnl": new_realized,
        }
    return {
        "quantity": raw_new_qty,
        "average_price": price,
        "realized_pnl": new_realized,
    }


def _withhold_cost(current: dict[str, Any]) -> None:
    current["_cost_withheld"] = True
    current.pop("_cost_by_symbol", None)
    current.pop("_cost_applied_fill_count", None)
    current.pop("_cost_pending_fills", None)


def _cost_is_available(current: dict[str, Any]) -> bool:
    if current.get("_cost_withheld"):
        return False
    if current.get("_cost_pending_fills"):
        return False
    if not isinstance(current.get("_cost_by_symbol"), dict):
        return False
    applied_fills = int(current.get("_cost_applied_fill_count") or 0)
    executed_fills = int(current.get("executed_trade_count") or 0)
    if applied_fills <= 0 or applied_fills != executed_fills:
        return False
    ledger_fill_count = current.get("ledger_fill_count")
    if (
        isinstance(ledger_fill_count, int)
        and not isinstance(ledger_fill_count, bool)
        and ledger_fill_count > applied_fills
    ):
        return False
    return True


def _apply_single_corporate_action_to_book(
    *,
    validated_ca: dict[str, Any],
    sym_hint: Optional[str],
    positions: dict[str, float],
    cost_by_symbol: Optional[dict[str, dict[str, Any]]],
    cost_active: bool,
    instrument_by_key: dict[str, Any],
    marks: Optional[dict[str, dict[str, Any]]],
) -> tuple[bool, float]:
    """Apply one validated corporate action to matching cash_share positions in-place.

    Returns ``(applied, total_cash_delta)``.
    """
    from services.execution.lean_runtime.paper_runtime import (
        compute_corporate_action_adjustment,
        symbol_matches_corporate_action,
    )

    aid = validated_ca["action_id"]
    matched_keys: list[str] = []
    if (
        sym_hint
        and sym_hint in positions
        and abs(float(positions.get(sym_hint) or 0.0)) > 1e-12
        and not sym_hint.startswith("ssf:")
        and (instrument_by_key.get(sym_hint) or {}).get("kind") != "stock_future"
    ):
        matched_keys.append(sym_hint)
    else:
        for p_key, p_qty in sorted(positions.items()):
            if abs(float(p_qty or 0.0)) <= 1e-12:
                continue
            if str(p_key).startswith("ssf:"):
                continue
            desc = instrument_by_key.get(p_key)
            if isinstance(desc, dict) and desc.get("kind") not in (None, "", "cash_share"):
                continue
            if symbol_matches_corporate_action(p_key, validated_ca):
                matched_keys.append(p_key)
    if not matched_keys:
        return False, 0.0

    total_cash_delta = 0.0
    for p_key in matched_keys:
        q0 = float(positions[p_key])
        prior_cost = cost_by_symbol.get(p_key) if isinstance(cost_by_symbol, dict) else None
        raw_old_avg = prior_cost.get("average_price") if isinstance(prior_cost, dict) else None
        old_avg = (
            float(raw_old_avg)
            if isinstance(raw_old_avg, (int, float))
            and not isinstance(raw_old_avg, bool)
            and math.isfinite(float(raw_old_avg))
            and float(raw_old_avg) > 0.0
            else None
        )
        calc = compute_corporate_action_adjustment(
            q0,
            old_avg if old_avg is not None else 1.0,
            old_avg if old_avg is not None else 1.0,
            validated_ca,
        )
        q1 = calc["quantity_after"]
        positions[p_key] = q1
        total_cash_delta += calc["cash_delta"]
        if cost_active and isinstance(cost_by_symbol, dict) and isinstance(prior_cost, dict):
            new_avg = (
                old_avg * validated_ca["price_factor"]
                if old_avg is not None and abs(q1) > 1e-12
                else None
            )
            realized_delta = (
                calc["cash_delta"]
                + (
                    (q1 * new_avg if new_avg is not None else 0.0)
                    - (q0 * old_avg if old_avg is not None else 0.0)
                )
                if old_avg is not None
                else calc["cash_delta"]
            )
            cost_by_symbol[p_key] = {
                **prior_cost,
                "quantity": q1,
                "average_price": new_avg,
                "realized_pnl": float(prior_cost.get("realized_pnl") or 0.0) + realized_delta,
            }
        if isinstance(marks, dict) and isinstance(marks.get(p_key), dict):
            m = dict(marks[p_key])
            m_as_of = str(m.get("as_of") or "")[:10]
            adj_marks = list(m.get("_adjusted_action_ids") or [])
            if (
                m_as_of
                and m_as_of < validated_ca["effective_date"]
                and aid not in adj_marks
            ):
                m["price"] = float(m["price"]) * validated_ca["price_factor"]
                adj_marks.append(aid)
                m["_adjusted_action_ids"] = adj_marks
                marks[p_key] = m
    return True, total_cash_delta


def _recompute_book_with_corporate_actions(current: dict[str, Any]) -> None:
    """Rebuild projected positions, cost basis, cash, and applied CAs in causal order.

    Fills and corporate actions may arrive out of order (e.g. ``BUY, SELL, CA`` or
    ``CA, BUY, SELL``) and across restarts. Rather than folding a corporate action
    against an arbitrary current book, replay the persisted causal fill/CA log at
    the committed ``ledger_fill_count`` / Taiwan ``effective_date`` boundary.
    When a legacy summary lacks a complete fill log and cannot prove the CA sits
    at the current causal frontier, fail closed with ``_corporate_action_order_error``.
    """
    ca_log = current.get("_corporate_action_log")
    if not isinstance(ca_log, dict) or not ca_log:
        current.pop("_corporate_action_order_error", None)
        return

    instrument_by_key = current.get("_instrument_by_key")
    instrument_by_key = instrument_by_key if isinstance(instrument_by_key, dict) else {}
    executed_fills = int(current.get("executed_trade_count") or 0)
    fill_log_complete = current.get("_book_fill_log_complete") is True or (
        executed_fills == 0 and not current.get("_book_fill_log")
    )

    if not fill_log_complete:
        # Legacy persisted summary without a complete fill log: allow incremental
        # fold ONLY when every unapplied CA is provably at the current causal frontier.
        applied_ids = list(current.get("_applied_corporate_action_ids") or [])
        unapplied = [
            (aid, entry)
            for aid, entry in sorted(
                ca_log.items(),
                key=lambda item: (
                    str((item[1].get("validated") or {}).get("effective_date") or ""),
                    item[0],
                ),
            )
            if aid not in applied_ids
        ]
        if not unapplied:
            current.pop("_corporate_action_order_error", None)
            return
        if current.get("_cost_pending_fills"):
            current["_corporate_action_order_error"] = "corporate_action_causal_order_mismatch"
            _withhold_cost(current)
            return
        last_fill = current.get("last_fill") if isinstance(current.get("last_fill"), dict) else None
        last_fill_dt = _parse_rfc3339(last_fill.get("at")) if last_fill else None
        for _aid, entry in unapplied:
            ca_lfc = entry.get("lfc")
            eff = str((entry.get("validated") or {}).get("effective_date") or "")
            eff_dt = _parse_rfc3339(f"{eff}T00:00:00+08:00") if eff else None
            if isinstance(ca_lfc, int):
                if ca_lfc != executed_fills:
                    current["_corporate_action_order_error"] = "corporate_action_causal_order_mismatch"
                    _withhold_cost(current)
                    return
            elif last_fill_dt is None or eff_dt is None or last_fill_dt >= eff_dt:
                current["_corporate_action_order_error"] = "corporate_action_causal_order_mismatch"
                _withhold_cost(current)
                return
        positions = dict(current.get("_positions_by_symbol") or {})
        cost_by_symbol = (
            dict(current["_cost_by_symbol"])
            if isinstance(current.get("_cost_by_symbol"), dict)
            else None
        )
        cost_active = isinstance(cost_by_symbol, dict) and not current.get("_cost_withheld")
        marks = (
            dict(current["_marks_by_symbol"])
            if isinstance(current.get("_marks_by_symbol"), dict)
            else None
        )
        for aid, entry in unapplied:
            validated_ca = entry["validated"]
            applied, cash_delta = _apply_single_corporate_action_to_book(
                validated_ca=validated_ca,
                sym_hint=entry.get("symbol_hint"),
                positions=positions,
                cost_by_symbol=cost_by_symbol,
                cost_active=cost_active,
                instrument_by_key=instrument_by_key,
                marks=marks,
            )
            if applied:
                raw_cash = _finite_number(entry.get("ledger_cash"))
                if raw_cash is not None:
                    current["ledger_cash"] = float(raw_cash)
                    current["ledger_cash_as_of"] = str(entry.get("created_at") or current.get("ledger_cash_as_of") or "")
                elif _finite_number(current.get("ledger_cash")) is not None:
                    current["ledger_cash"] = float(current["ledger_cash"]) + cash_delta
                    current["ledger_cash_as_of"] = str(entry.get("created_at") or current.get("ledger_cash_as_of") or "")
                applied_ids.append(aid)
        current["_positions_by_symbol"] = positions
        if isinstance(cost_by_symbol, dict):
            current["_cost_by_symbol"] = cost_by_symbol
        if isinstance(marks, dict):
            current["_marks_by_symbol"] = marks
        current["_applied_corporate_action_ids"] = applied_ids
        current.pop("_corporate_action_order_error", None)
        return

    fill_log = [f for f in (current.get("_book_fill_log") or []) if isinstance(f, dict)]
    fut_log = [fs for fs in (current.get("_futures_settlement_log") or []) if isinstance(fs, dict)]
    present_lfcs = {
        int(f["lfc"])
        for f in fill_log
        if isinstance(f.get("lfc"), int) and not isinstance(f.get("lfc"), bool) and int(f["lfc"]) >= 1
    }
    all_fills_have_lfc = all(
        isinstance(f.get("lfc"), int) and not isinstance(f.get("lfc"), bool) and int(f["lfc"]) >= 1
        for f in fill_log
    )

    # Ensure every CA fill boundary has all prerequisite fills present before folding.
    for aid, entry in sorted(ca_log.items()):
        ca_lfc = entry.get("lfc")
        if isinstance(ca_lfc, int) and not isinstance(ca_lfc, bool) and ca_lfc > 0:
            missing = [k for k in range(1, ca_lfc + 1) if k not in present_lfcs]
            if missing:
                current["_corporate_action_order_error"] = (
                    f"corporate_action_fill_gap: action_id={aid} requires fills 1..{ca_lfc}"
                )
                return
    if present_lfcs:
        max_lfc = max(present_lfcs)
        if any(k not in present_lfcs for k in range(1, max_lfc + 1)):
            current["_corporate_action_order_error"] = (
                "corporate_action_fill_gap: missing earlier ledger fill before corporate action replay"
            )
            return

    use_lfc_order = all_fills_have_lfc and all(
        isinstance(entry.get("lfc"), int) and not isinstance(entry.get("lfc"), bool)
        for entry in ca_log.values()
    )
    epoch_min = datetime.min.replace(tzinfo=timezone.utc)
    timeline: list[tuple[Any, str, dict[str, Any]]] = []
    for idx, f in enumerate(fill_log):
        f_dt = _parse_rfc3339(f.get("created_at")) or epoch_min
        lfc_val = int(f["lfc"]) if isinstance(f.get("lfc"), int) and not isinstance(f.get("lfc"), bool) else 0
        if use_lfc_order:
            key = (lfc_val, 0, f_dt, str(f.get("event_id") or ""), idx)
        else:
            key = (f_dt, 1, lfc_val, str(f.get("event_id") or ""), idx)
        timeline.append((key, "fill", f))
    for aid, entry in ca_log.items():
        validated_ca = entry["validated"]
        eff = str(validated_ca.get("effective_date") or "")
        eff_dt = _parse_rfc3339(f"{eff}T00:00:00+08:00") or _parse_rfc3339(entry.get("created_at")) or epoch_min
        if use_lfc_order:
            key = (int(entry["lfc"]), 1, eff_dt, aid, 0)
        else:
            key = (eff_dt, 0, 0, aid, 0)
        timeline.append((key, "ca", entry))
    for idx, fs in enumerate(fut_log):
        fs_dt = _parse_rfc3339(fs.get("created_at")) or epoch_min
        if use_lfc_order:
            prior_lfc = max(
                (
                    int(f["lfc"])
                    for f in fill_log
                    if (_parse_rfc3339(f.get("created_at")) or epoch_min) <= fs_dt
                ),
                default=0,
            )
            key = (prior_lfc, 2, fs_dt, str(fs.get("event_id") or ""), idx)
        else:
            key = (fs_dt, 2, 0, str(fs.get("event_id") or ""), idx)
        timeline.append((key, "futures_settled", fs))
    timeline.sort(key=lambda item: item[0])

    positions: dict[str, float] = {}
    cost_by_symbol: dict[str, dict[str, Any]] = {}
    cost_ok = True
    applied_cost_lfc = 0
    applied_ca_ids: list[str] = []
    running_cash: Optional[float] = None
    running_cash_lfc = 0
    running_cash_as_of: Optional[str] = None
    marks = (
        dict(current["_marks_by_symbol"])
        if isinstance(current.get("_marks_by_symbol"), dict)
        else None
    )

    for _sort_key, item_kind, item in timeline:
        if item_kind == "fill":
            sym = item.get("symbol")
            qty = _finite_number(item.get("quantity"))
            px = _finite_positive(item.get("price"))
            raw_lfc = item.get("lfc")
            usable_lfc = isinstance(raw_lfc, int) and not isinstance(raw_lfc, bool) and raw_lfc >= 1
            mult = _finite_positive(item.get("multiplier")) or 1.0
            if sym is not None and qty is not None:
                positions[sym] = float(positions.get(sym, 0.0)) + qty
            if (
                cost_ok
                and usable_lfc
                and raw_lfc == applied_cost_lfc + 1
                and isinstance(sym, str)
                and sym.strip()
                and qty is not None
                and qty != 0.0
                and px is not None
            ):
                cost_by_symbol[sym] = _fold_symbol_cost(
                    cost_by_symbol.get(sym),
                    qty,
                    px,
                    mult,
                    item.get("cost"),
                    item.get("kind"),
                )
                applied_cost_lfc += 1
            else:
                cost_ok = False
            fill_cash = _finite_number(item.get("cash"))
            if fill_cash is not None and usable_lfc:
                running_cash = fill_cash
                running_cash_lfc = max(running_cash_lfc, raw_lfc)
                if item.get("created_at"):
                    running_cash_as_of = str(item["created_at"])
        elif item_kind == "ca":
            validated_ca = item["validated"]
            aid = validated_ca["action_id"]
            if aid in applied_ca_ids:
                continue
            applied, cash_delta = _apply_single_corporate_action_to_book(
                validated_ca=validated_ca,
                sym_hint=item.get("symbol_hint"),
                positions=positions,
                cost_by_symbol=cost_by_symbol if cost_ok else None,
                cost_active=cost_ok,
                instrument_by_key=instrument_by_key,
                marks=marks,
            )
            if applied:
                ca_cash = _finite_number(item.get("ledger_cash"))
                if ca_cash is not None:
                    running_cash = ca_cash
                    if item.get("created_at"):
                        running_cash_as_of = str(item["created_at"])
                elif running_cash is not None:
                    running_cash = running_cash + cash_delta
                    if item.get("created_at"):
                        running_cash_as_of = str(item["created_at"])
                applied_ca_ids.append(aid)
        elif item_kind == "futures_settled":
            settled_key = str(item.get("instrument_id") or "").strip()
            if settled_key and settled_key in positions:
                positions[settled_key] = 0.0
                realized_delta = _finite_number(item.get("realized_pnl"))
                if cost_ok and realized_delta is not None:
                    prior = cost_by_symbol.get(settled_key) or {}
                    settle_cost = _finite_number(item.get("cost"))
                    settle_known = (
                        _entry_costs_known(prior, "stock_future")
                        and settle_cost is not None
                    )
                    ev_id = str(item.get("event_id") or "")
                    cost_by_symbol[settled_key] = {
                        "quantity": 0.0,
                        "average_price": None,
                        "realized_pnl": float(prior.get("realized_pnl") or 0.0) + realized_delta,
                        "costs": float(prior.get("costs") or 0.0)
                        + (settle_cost if settle_known else 0.0),
                        "costs_known": settle_known,
                        "settled_event_ids": [
                            *(prior.get("settled_event_ids") or []),
                            *([ev_id] if ev_id else []),
                        ],
                    }
                else:
                    cost_ok = False

    current["_positions_by_symbol"] = positions
    if cost_ok and fill_log:
        current.pop("_cost_withheld", None)
        current.pop("_cost_pending_fills", None)
        current["_cost_by_symbol"] = cost_by_symbol
        current["_cost_applied_fill_count"] = applied_cost_lfc
    elif not fill_log:
        current.pop("_cost_pending_fills", None)
    else:
        _withhold_cost(current)
    if isinstance(marks, dict):
        current["_marks_by_symbol"] = marks
    if running_cash is not None:
        current["ledger_cash"] = running_cash
        current["ledger_cash_fill_count"] = max(
            int(current.get("ledger_cash_fill_count") or 0), running_cash_lfc
        )
        if running_cash_as_of:
            current["ledger_cash_as_of"] = running_cash_as_of
    current["_applied_corporate_action_ids"] = applied_ca_ids
    current.pop("_corporate_action_order_error", None)


def _book_view(current: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The stored runtime ledger book as summary position inputs, or None without a book.

    Ownership is settled when the book is stored: step 1 drops a book that is
    not proven to be the same account on a binding replacement. Supersession
    by another summary is decided by the caller.
    """
    stored = current.get("ledger_book")
    if not isinstance(stored, dict) or not isinstance(stored.get("account_facts"), dict):
        return None
    facts = stored["account_facts"]
    refusal = stored.get("refusal")
    if isinstance(refusal, dict) and refusal.get("code") and _later_than(refusal.get("at"), stored.get("event_time")):
        return {"unavailable": str(refusal["code"]), "lineage": facts.get("binding_lineage")}
    rows = facts.get("positions")
    if not isinstance(rows, list):
        return {"unavailable": str(facts.get("unavailable_reason") or "paper_ledger_positions_unavailable"),
                "lineage": facts.get("binding_lineage")}
    instrument_by_key = _label_map_with_spill(current, "_instrument_by_key")
    positions: dict[str, Any] = {}
    cost_by_key: dict[str, Any] = {}
    descriptors: dict[str, Any] = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("quantity"):
            continue
        kind = row.get("kind")
        instrument_id = row.get("instrument_id")
        key = instrument_id if kind == "stock_future" and instrument_id else row.get("symbol")
        if not key:
            continue
        desc: dict[str, Any] = {"symbol": row.get("symbol") or key, "instrument_id": instrument_id,
                                "kind": kind, "multiplier": row.get("multiplier")}
        if row.get("contract_month"):
            desc["contract_month"] = row["contract_month"]
        recomputed = instrument_by_key.get(key)
        if kind == "stock_future" and isinstance(recomputed, dict):
            desc["margin_reserved"] = recomputed.get("margin_reserved")
        positions[key] = row["quantity"]
        descriptors[key] = desc
        cost_by_key[key] = {
            "average_price": row.get("average_entry_price"),
            "realized_pnl": row.get("realized_pnl") or 0.0,
            "costs": row.get("costs") or 0.0,
            "costs_known": True,
        }
    return {"unavailable": None, "positions": positions, "costs": cost_by_key,
            "descriptors": descriptors, "lineage": facts.get("binding_lineage")}


def _book_signature(current: Optional[dict[str, Any]]) -> Any:
    stored = (current or {}).get("ledger_book")
    if not isinstance(stored, dict):
        return None
    refusal = stored.get("refusal")
    return (stored.get("revision"), stored.get("binding_id"), stored.get("event_time"),
            refusal.get("code") if isinstance(refusal, dict) else None,
            refusal.get("at") if isinstance(refusal, dict) else None)


def _book_supersedes(newer: dict[str, Any], older: dict[str, Any]) -> bool:
    """``newer`` (another summary's stored book) replaces ``older`` for the same account."""
    if not isinstance(newer, dict) or not isinstance(older, dict):
        return False
    return newer.get("binding_id") != older.get("binding_id") and _book_is_newer(newer, older, cross_summary=True)


def _rebuild_positions(
    current: dict[str, Any],
    *,
    reference_at: Optional[datetime] = None,
    book_superseded: bool = False,
) -> None:
    """Project fill-derived quantities, joined with accepted valuation marks.

    Marks are only joined when they belong to the current binding generation
    and the exact symbol; a position without one stays explicitly unmarked.
    """
    ledger_fill_count = current.get("ledger_fill_count")
    executed_fills = int(current.get("executed_trade_count") or 0)
    switch = current.get(_BINDING_SWITCH_KEY)
    if isinstance(switch, dict):
        # A new binding whose book is not here yet: nothing of the previous book or of a recompute is shown.
        current["positions_source"] = "ledger_book_unavailable"
        current.update(positions=[], position_count=None, positions_status="unavailable",
                       positions_unavailable_reason=_switch_unavailable_reason(switch))
        current.pop("positions_unavailable_error_class", None)
        current.pop("positions_by_underlying", None)
        return
    book = None if book_superseded else _book_view(current)
    # Readers follow this instead of repeating the book-or-recompute rule.
    current["positions_source"] = ("recompute" if book is None else
                                   "ledger_book_unavailable" if book["unavailable"] else "ledger_book")
    if book_superseded and isinstance(current.get("ledger_book"), dict):
        # Back to the recompute's own lineage (the book's was written below).
        book_lineage = (current["ledger_book"].get("account_facts") or {}).get("binding_lineage")
        if "_paper_account" in current:
            current["paper_account_lineage_binding_ids"] = list(current.get("_paper_account_lineage") or [])
        elif book_lineage and current.get("paper_account_lineage_binding_ids") == book_lineage:
            current.pop("paper_account_lineage_binding_ids", None)
    if book is not None:
        if isinstance(book.get("lineage"), list):
            current["paper_account_lineage_binding_ids"] = list(book["lineage"])
        else:
            current.pop("paper_account_lineage_binding_ids", None)
        if book["unavailable"]:
            current.update(positions=[], position_count=None, positions_status="unavailable",
                           positions_unavailable_reason=book["unavailable"])
            current.pop("positions_unavailable_error_class", None)
            current.pop("positions_by_underlying", None)
            return
    if book is None and current.get("_paper_account_recovery_error"):
        current.update(positions=[], position_count=None, positions_status="unavailable",
                       positions_unavailable_reason=current["_paper_account_recovery_error"])
        error_class = current.get("_paper_account_recovery_error_class")
        if isinstance(error_class, str) and error_class:
            current["positions_unavailable_error_class"] = error_class
        else:
            current.pop("positions_unavailable_error_class", None)
        current.pop("positions_by_underlying", None)
        return
    if book is None and current.get("_corporate_action_order_error"):
        current.update(positions=[], position_count=None, positions_status="unavailable",
                       positions_unavailable_reason=current["_corporate_action_order_error"])
        current.pop("positions_unavailable_error_class", None)
        current.pop("positions_by_underlying", None)
        return
    if (
        book is None
        and isinstance(ledger_fill_count, int)
        and not isinstance(ledger_fill_count, bool)
        and ledger_fill_count > executed_fills
    ):
        # The runtime ledger (authoritative, carried by pnl/drawdown snapshots)
        # has committed more fills than this projection received as fill
        # events. Quantities summed from the received fills would present a
        # stale open position as current, so withhold them instead.
        current["positions"] = []
        current["position_count"] = None
        current.pop("positions_by_underlying", None)
        current["positions_status"] = "unavailable"
        current["positions_unavailable_reason"] = (
            f"fill_event_gap: runtime ledger fill_count={ledger_fill_count} "
            f"but {executed_fills} fill event(s) projected"
        )
        current.pop("positions_unavailable_error_class", None)
        return
    current.pop("positions_status", None)
    current.pop("positions_unavailable_reason", None)
    current.pop("positions_unavailable_error_class", None)
    positions = current.get("_positions_by_symbol")
    marks = current.get("_marks_by_symbol")
    if not isinstance(positions, dict):
        positions = {}
    if not isinstance(marks, dict):
        marks = {}
    cost_available = _cost_is_available(current)
    cost_by_symbol = (
        current.get("_cost_by_symbol")
        if cost_available and isinstance(current.get("_cost_by_symbol"), dict)
        else {}
    )
    currency_by_symbol = _label_map_with_spill(current, "_currency_by_symbol")
    broker_by_symbol = _label_map_with_spill(current, "_broker_by_symbol")
    instrument_by_key = _label_map_with_spill(current, "_instrument_by_key")
    decision_by_key = _label_map_with_spill(current, "_decision_by_key")
    if book is not None:
        positions, cost_by_symbol, instrument_by_key = book["positions"], book["costs"], book["descriptors"]
    binding_id = str(current.get("binding_id") or "")
    margins = current.get("_valuation_margins")
    valuation_margins = (
        margins["rows"] if isinstance(margins, dict) and margins.get("binding_id") == binding_id
        and isinstance(margins.get("rows"), dict) else {}
    )
    failure = current.get("_valuation_failure")
    latest_event_at = reference_at or _parse_rfc3339(
        current.get("_binding_latest_event_at") or current.get("last_event_at")
    )
    rows = []
    for position_key, quantity in sorted(positions.items()):
        if not quantity:
            continue
        # ``position_key`` is the symbol for a cash share and the instrument_id
        # for a stock future; ``symbol`` is always the underlying/native symbol.
        descriptor = instrument_by_key.get(position_key)
        if not isinstance(descriptor, dict):
            descriptor = {}
        symbol = descriptor.get("symbol") or position_key
        multiplier = _finite_positive(descriptor.get("multiplier")) or 1.0
        row: dict[str, Any] = {"symbol": symbol, "quantity": quantity}
        if descriptor.get("instrument_id"):
            row["instrument_id"] = descriptor["instrument_id"]
            if descriptor.get("kind"):
                row["kind"] = descriptor["kind"]
            row["multiplier"] = multiplier
            if descriptor.get("contract_month"):
                row["contract_month"] = descriptor["contract_month"]
            if descriptor.get("kind") == "stock_future":
                # The latest valuation's margin moves with the marks; the fill's margin (the margin at the
                # last fill) is only the fallback until a runtime sends it.
                valued = valuation_margins.get(position_key)
                row["margin_reserved"] = _round6(
                    float(valued if valued is not None else descriptor.get("margin_reserved") or 0.0)
                )
        decision_identity = decision_by_key.get(position_key)
        if isinstance(decision_identity, dict):
            for identity_key in ("decision_id", "reason_code"):
                if decision_identity.get(identity_key):
                    row[identity_key] = decision_identity[identity_key]
        fill_currency = currency_by_symbol.get(position_key)
        if isinstance(fill_currency, str) and fill_currency.strip():
            row["currency"] = fill_currency.strip()
        fill_broker = broker_by_symbol.get(position_key)
        if isinstance(fill_broker, str) and fill_broker.strip():
            row["broker_id"] = fill_broker.strip()
        sym_cost = cost_by_symbol.get(position_key) if isinstance(cost_by_symbol, dict) else None
        raw_avg = sym_cost.get("average_price") if isinstance(sym_cost, dict) else None
        unrounded_avg: Optional[float] = (
            float(raw_avg)
            if isinstance(raw_avg, (int, float))
            and not isinstance(raw_avg, bool)
            and math.isfinite(float(raw_avg))
            and float(raw_avg) > 0.0
            else None
        )
        if unrounded_avg is not None and isinstance(sym_cost, dict):
            unrounded_realized = float(sym_cost.get("realized_pnl") or 0.0)
            row["average_price"] = _round6(unrounded_avg)
            row["gross_realized_pnl"] = _round6(unrounded_realized)
            costs_known = _entry_costs_known(sym_cost, descriptor.get("kind"))
            if costs_known:
                unrounded_costs = float(sym_cost.get("costs") or 0.0)
                row["costs"] = _round6(unrounded_costs)
                # Recognized costs are cash expenses already paid: they are
                # part of net realized PnL, never of unrealized or margin.
                row["realized_pnl"] = _round6(unrounded_realized - unrounded_costs)
            else:
                row["costs_status"] = "unknown"
        failed_symbols = failure.get("symbols") if isinstance(failure, dict) else None
        failure_applies = isinstance(failure, dict) and (
            not failed_symbols
            or symbol in failed_symbols
            or position_key in failed_symbols
        )
        mark = marks.get(position_key)
        if isinstance(mark, dict) and str(mark.get("binding_id") or "") == binding_id:
            if failure_applies:
                # The producer's latest valuation attempt failed: keep the last
                # known quote only as explicitly unavailable provenance.
                row["mark_unavailable_reason"] = failure.get("code") or failure.get("status")
                row["last_known_mark_price"] = mark["price"]
                row["last_known_mark_as_of"] = mark["as_of"]
                row["last_known_mark_source_ref"] = mark["source_ref"]
                if isinstance(mark.get("observed_at"), str) and mark["observed_at"]:
                    row["last_known_mark_observed_at"] = mark["observed_at"]
                if isinstance(mark.get("lineage"), dict) and mark["lineage"]:
                    row["last_known_mark_lineage"] = _clone_json_value(
                        mark["lineage"]
                    )
                if (
                    isinstance(mark.get("calendar_evidence"), dict)
                    and mark["calendar_evidence"]
                ):
                    row["last_known_mark_calendar_evidence"] = _clone_json_value(
                        mark["calendar_evidence"]
                    )
                if mark.get("quote_currency"):
                    row["currency"] = mark["quote_currency"]
                rows.append(row)
                continue
            mark_as_of = _parse_rfc3339(mark.get("as_of"))
            symbol_stale = mark_as_of is None or bool(mark.get("provenance_invalid"))
            if (
                not symbol_stale
                and latest_event_at is not None
                and mark_as_of is not None
            ):
                symbol_stale = not is_portfolio_mark_fresh(
                    # A stock future's mark is keyed and aged by its contract
                    # instrument id, not by the underlying cash symbol.
                    symbol=position_key if position_key.startswith("ssf:") else symbol,
                    mark_as_of=mark_as_of,
                    now_dt=latest_event_at,
                    max_mark_age_seconds=172800.0,
                    observed_at=mark.get("observed_at"),
                    lineage=mark.get("lineage"),
                    calendar_evidence=mark.get("calendar_evidence"),
                )
            if symbol_stale:
                row["mark_stale"] = True
                row["last_known_mark_price"] = mark["price"]
                row["last_known_mark_as_of"] = mark["as_of"]
                row["last_known_mark_source_ref"] = mark["source_ref"]
                if isinstance(mark.get("observed_at"), str) and mark["observed_at"]:
                    row["last_known_mark_observed_at"] = mark["observed_at"]
                if isinstance(mark.get("lineage"), dict) and mark["lineage"]:
                    row["last_known_mark_lineage"] = _clone_json_value(
                        mark["lineage"]
                    )
                if (
                    isinstance(mark.get("calendar_evidence"), dict)
                    and mark["calendar_evidence"]
                ):
                    row["last_known_mark_calendar_evidence"] = _clone_json_value(
                        mark["calendar_evidence"]
                    )
                if mark.get("quote_currency"):
                    row["currency"] = mark["quote_currency"]
                rows.append(row)
                continue
            row["mark_price"] = mark["price"]
            row["mark_as_of"] = mark["as_of"]
            row["mark_source_ref"] = mark["source_ref"]
            row["market_value"] = round(
                float(quantity) * multiplier * float(mark["price"]), 6
            )
            if unrounded_avg is not None and row.get("costs_status") != "unknown":
                row["unrealized_pnl"] = _round6(
                    float(quantity) * multiplier * (float(mark["price"]) - unrounded_avg)
                )
            if isinstance(mark.get("observed_at"), str) and mark["observed_at"]:
                row["mark_observed_at"] = mark["observed_at"]
            if isinstance(mark.get("lineage"), dict) and mark["lineage"]:
                row["mark_lineage"] = _clone_json_value(mark["lineage"])
            if (
                isinstance(mark.get("calendar_evidence"), dict)
                and mark["calendar_evidence"]
            ):
                row["mark_calendar_evidence"] = _clone_json_value(
                    mark["calendar_evidence"]
                )
            if mark.get("quote_currency"):
                row["currency"] = mark["quote_currency"]
        elif failure_applies:
            reason = failure.get("code") or failure.get("status")
            if reason:
                row["mark_unavailable_reason"] = reason
        rows.append(row)
    current["positions"] = rows
    current["position_count"] = len(rows)
    by_underlying: dict[str, dict[str, Any]] = {}
    for row in rows:
        group = by_underlying.setdefault(
            str(row["symbol"]), {"net_delta_units": 0.0, "instruments": []}
        )
        group["net_delta_units"] = _round6(
            group["net_delta_units"]
            + float(row["quantity"]) * float(row.get("multiplier") or 1.0)
        )
        group["instruments"].append(
            {
                key: row[key]
                for key in (
                    "instrument_id",
                    "kind",
                    "quantity",
                    "multiplier",
                    "contract_month",
                    "margin_reserved",
                    "currency",
                )
                if key in row
            }
        )
    if by_underlying:
        current["positions_by_underlying"] = by_underlying
    else:
        current.pop("positions_by_underlying", None)


def _summary_identity(payload: dict[str, Any]) -> Optional[tuple[str, str]]:
    runtime_id = str(payload.get("runtime_id") or "").strip()
    if not runtime_id:
        return None
    tenant_id = str(payload.get("tenant_id") or "").strip()
    envelope = payload.get("correlation_envelope")
    envelope_tenant_id = (
        str(envelope.get("tenant_id") or "").strip()
        if isinstance(envelope, dict)
        else ""
    )
    if tenant_id and envelope_tenant_id and tenant_id != envelope_tenant_id:
        return None
    return tenant_id or envelope_tenant_id, runtime_id


def _summary_key(payload: dict[str, Any]) -> Optional[str]:
    identity = _summary_identity(payload)
    if identity is None:
        return None
    # Persist a collision-safe composite key while keeping the summary payload
    # and HTTP contract unchanged. Legacy unscoped records remain isolated
    # under an empty tenant and are never returned to a scoped caller.
    return json.dumps(identity, separators=(",", ":"), ensure_ascii=False)


def _json_safe_object(value: Any) -> Optional[dict[str, Any]]:
    """Return a detached JSON object, or None for unsafe/non-object input."""
    if not isinstance(value, dict):
        return None
    try:
        cloned = json.loads(json.dumps(value))
    except (TypeError, ValueError):
        return None
    return cloned if isinstance(cloned, dict) else None


def _clone_json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _clone_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clone_json_value(item) for item in value]
    return value


def _json_value_equal(left: Any, right: Any) -> bool:
    if left is right:
        return True
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if len(left) != len(right):
            return False
        return all(k in right and _json_value_equal(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(_json_value_equal(a, b) for a, b in zip(left, right))
    return left == right


_OPEN_SUMMARY_STORES: weakref.WeakSet[RuntimeSummaryProjectionStore] = weakref.WeakSet()


def _flush_open_summary_stores() -> None:
    for store in list(_OPEN_SUMMARY_STORES):
        try:
            store.flush()
        except Exception:  # noqa: BLE001
            pass


atexit.register(_flush_open_summary_stores)


def _append_recent_lifecycle_event_id(
    values: Any,
    event_id: Any,
    *,
    limit: int,
) -> list[str]:
    """Return an ordered, deduplicated, bounded lifecycle receipt list."""
    recent: list[str] = []
    seen: set[str] = set()
    if isinstance(values, list):
        for value in values:
            normalized = str(value or "").strip()
            if normalized and normalized not in seen:
                recent.append(normalized)
                seen.add(normalized)
    normalized_event_id = str(event_id or "").strip()
    if normalized_event_id:
        # A replay through this projection becomes the most recent observation
        # without creating a second receipt, keeping the history tail aligned
        # with last_lifecycle_identity.
        recent = [value for value in recent if value != normalized_event_id]
        recent.append(normalized_event_id)
    return recent[-limit:]


def _bound_account_series(current: dict[str, Any], *, event_at: Optional[datetime]) -> None:
    """Keep original facts in the current and previous UTC calendar quarters.

    Use the newest observed boundary, never arrival order or wall time, so a
    delayed delivery/restart cannot move retention backwards. Undated evidence
    stays visible to fail-closed consumers rather than inventing a timestamp.
    """
    lineage = current.get("paper_account_lineage_binding_ids")
    if not lineage:
        return  # Unverified/binding-scoped histories keep their existing behaviour.
    boundaries = [event_at] if event_at is not None else []
    _, prior_at = _strict_rfc3339(current.get("_binding_latest_event_at") or current.get("last_event_at"))
    if prior_at is not None:
        boundaries.append(prior_at)
    for key in _PAPER_ACCOUNT_SERIES_KEYS:
        if key not in current:
            continue
        history = current[key]
        history = [row for row in history if row.get("binding_id") in lineage]
        current[key] = history
        for row in history:
            _, at = _strict_rfc3339(row.get("as_of"))
            if at is not None:
                boundaries.append(at)
    if not boundaries:
        return
    newest = max(boundaries)
    quarter_month = ((newest.month - 1) // 3) * 3 + 1
    floor = datetime(newest.year if quarter_month > 1 else newest.year - 1,
                     quarter_month - 3 if quarter_month > 1 else 10, 1, tzinfo=timezone.utc)
    for key in _PAPER_ACCOUNT_SERIES_KEYS:
        if key in current:
            current[key] = [row for row in current[key]
                            if (at := _strict_rfc3339(row.get("as_of"))[1]) is None or at >= floor]


def _order_execution_observations(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Retain facts, not event-level fill rates or process-local counters."""
    kind = event.get("event_type")
    if kind not in {"order_submitted", "order_rejection", "paper_fill_simulated"}:
        return []
    metrics = event.get("metrics") or {}
    metadata = event.get("metadata") or {}
    event_id = event.get("event_id")
    common = {
        "runtime_id": event.get("runtime_id"),
        "binding_id": event.get("binding_id") or event.get("runtime_binding_id"),
        "order_id": metadata.get("order_id") or metadata.get("broker_order_id") or event_id,
        "event_id": event_id,
    }
    facts = []
    # New fill events carry the original request as a self-contained fact.
    # Legacy fills lacking it remain unknown rather than assuming full fills.
    if kind != "paper_fill_simulated" or "order_quantity" in metrics:
        quantity = metrics.get("order_quantity", metrics.get("requested_quantity"))
        quantity = _finite_number(quantity)
        facts.append({**common, "kind": "submission",
                      "as_of": metadata.get("order_submitted_at") or event.get("created_at"),
                      "quantity": abs(quantity) if quantity is not None else None})
    if kind == "paper_fill_simulated":
        quantity = _finite_number(metrics.get("fill_quantity"))
        facts.append({**common, "kind": "fill", "as_of": event.get("created_at"),
                      "fill_id": metadata.get("fill_id") or event_id,
                      "quantity": abs(quantity) if quantity is not None else None})
    return facts


def period_fill_rate(
    runtime_ids: list[str], records: list[dict[str, Any]],
    window: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Quantity-weighted completion of orders submitted in [start, end) UTC.

    Includes rejected execution requests (including pre-broker risk rejects),
    excludes no-op decisions, and counts only fills observed inside the same
    window. Retried facts deduplicate by order/fill identity. Legacy scalar
    rates, missing requests and conflicting evidence cannot supply a ratio.
    """
    details: dict[str, Any] = {
        "status": "unknown", "reason": "no_submitted_orders",
        "basis": "filled_quantity_over_submitted_quantity",
        "unit": "absolute_order_quantity", "numerator": None, "denominator": None,
        "window": window, "sources": [],
    }
    result = {"fill_rate": None, "fill_rate_details": details}
    start = end = None
    if window is not None:
        _, start = _strict_rfc3339(window.get("start_at"))
        _, end = _strict_rfc3339(window.get("end_exclusive_at"))
        if start is None or end is None or start >= end:
            details["reason"] = "invalid_fill_rate_window"
            return result
    orders: dict[tuple[str, str, str], dict[str, Any]] = {}
    observed_runtimes = set()
    all_times = []
    for record in records:
        runtime_id = record.get("runtime_id")
        if runtime_id not in runtime_ids:
            continue
        facts = record.get("order_execution_observations", [])
        if not isinstance(facts, list):
            details["reason"] = "invalid_order_execution_observation"
            return result
        for fact in facts:
            if not isinstance(fact, dict):
                details["reason"] = "invalid_order_execution_observation"
                return result
            _, at = _strict_rfc3339(fact.get("as_of"))
            # Undated facts cannot be assigned safely to a period.
            if at is None:
                details["reason"] = "invalid_order_execution_timestamp"
                return result
            binding_id = fact.get("binding_id")
            order_id = fact.get("order_id")
            if (fact.get("runtime_id") != runtime_id
                    or any(not isinstance(value, str) or not value.strip()
                           for value in (binding_id, order_id, fact.get("event_id")))
                    or (record.get("binding_id") and record["binding_id"] != binding_id)):
                details["reason"] = "order_execution_identity_mismatch"
                return result
            key = (runtime_id, binding_id, order_id)
            order = orders.setdefault(key, {"submission": None, "fills": {}, "events": set()})
            quantity = _finite_number(fact.get("quantity"))
            value = (at, quantity)
            if fact.get("kind") == "submission":
                previous = order["submission"]
                if previous is not None and previous != value:
                    order["conflict"] = True
                order["submission"] = value
            elif (fact.get("kind") == "fill" and isinstance(fact.get("fill_id"), str)
                  and fact["fill_id"].strip()):
                fill_id = fact["fill_id"]
                previous = order["fills"].get(fill_id)
                if previous is not None and previous != value:
                    order["conflict"] = True
                order["fills"][fill_id] = value
            else:
                details["reason"] = "invalid_order_execution_observation"
                return result
            order["events"].add((at, fact["event_id"]))
    numerator = denominator = 0.0
    for (runtime_id, binding_id, order_id), order in sorted(orders.items()):
        submission = order["submission"]
        in_window = lambda at: start is None or start <= at < end
        fills = [(at, qty) for at, qty in order["fills"].values() if in_window(at)]
        if submission is None:
            if fills:
                details["reason"] = "missing_submitted_quantity"
                return result
            continue
        submitted_at, submitted = submission
        if not in_window(submitted_at):
            continue
        if (order.get("conflict") or submitted is None or submitted <= 0
                or any(qty is None or qty <= 0 or at < submitted_at for at, qty in fills)):
            details["reason"] = "invalid_or_conflicting_order_quantities"
            return result
        filled = sum(qty for _, qty in fills)
        if filled > submitted or not math.isfinite(filled):
            details["reason"] = "filled_quantity_exceeds_submitted"
            return result
        numerator += filled
        denominator += submitted
        observed_runtimes.add(runtime_id)
        all_times.extend([submitted_at, *(at for at, _ in fills)])
        details["sources"].append({
            "runtime_id": runtime_id, "binding_id": binding_id, "order_id": order_id,
            "submitted_at": submitted_at.isoformat().replace("+00:00", "Z"),
            "submitted_quantity": submitted, "filled_quantity": filled,
            "event_ids": sorted({event_id for at, event_id in order["events"] if in_window(at)}),
        })
    if not runtime_ids or observed_runtimes != set(runtime_ids):
        details["reason"] = "missing_runtime_submitted_orders" if observed_runtimes else "no_submitted_orders"
        return result
    if not math.isfinite(numerator) or not math.isfinite(denominator):
        details["reason"] = "nonfinite_order_totals"
        return result
    if window is None:
        details["window"] = {
            "start_at": min(all_times).isoformat().replace("+00:00", "Z"),
            "as_of": max(all_times).isoformat().replace("+00:00", "Z"),
            "timezone": "UTC", "basis": "retained_order_observations",
        }
    details.update(status="known", reason=None, numerator=numerator, denominator=denominator)
    result["fill_rate"] = numerator / denominator
    return result


class RuntimeSummaryProjectionStore:
    """Small telemetry-owned read model for BFF runtime status surfaces."""

    _FULL_PERSIST_INTERVAL_SECONDS: float = 60.0

    def __init__(
        self,
        path: Optional[str | Path] = None,
        *,
        heartbeat_stale_after_seconds: int = 90,
        recent_lifecycle_event_limit: int = _DEFAULT_RECENT_LIFECYCLE_EVENT_LIMIT,
    ) -> None:
        self._path = Path(path) if path else None
        self._delta_path = (
            self._path.with_name(f"{self._path.name}.delta.jsonl")
            if self._path is not None
            else None
        )
        self._heartbeat_stale_after_seconds = max(int(heartbeat_stale_after_seconds), 1)
        self._recent_lifecycle_event_limit = max(int(recent_lifecycle_event_limit), 1)
        self._lock = threading.RLock()
        self._summaries: dict[str, dict[str, Any]] = {}
        self._dirty_since_full_persist = False
        self._last_full_persist_at: Optional[float] = None
        self._full_persist_count = 0
        self._delta_persist_count = 0
        self._delta_fd: Optional[int] = None
        self._load_normalized_cash_keys: set[str] = set()
        self._paper_account_binding_store: Any = None
        self._paper_account_history_reader: Any = None
        self._paper_account_attempts: dict[str, str] = {}
        # (summary_key, binding_id) -> (delay_seconds, monotonic due time)
        self._paper_account_retries: dict[tuple[str, str], tuple[float, float]] = {}
        self._load()
        if self._path is not None:
            _OPEN_SUMMARY_STORES.add(self)

    @property
    def path(self) -> Optional[str]:
        return str(self._path) if self._path else None

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "summary_count": len(self._summaries),
                "path": self.path,
                "heartbeat_stale_after_seconds": self._heartbeat_stale_after_seconds,
                "recent_lifecycle_event_limit": self._recent_lifecycle_event_limit,
            }

    _VALID_STAGES = frozenset({"paper", "canary", "live", "frozen"})

    def set_paper_account_history_source(self, binding_store: Any, reader: Any) -> None:
        """Use the existing bounded durable reader to recover each binding's book.

        Reads occur on the first accepted event after boot/rollover, never on a
        BFF GET. A transient failure is read again on a later event of the same
        binding, after 60 s and then doubling up to 15 minutes; any other refusal
        stands until restart. No new writer, polling job, retained-only fallback
        or runtime-manager authority is added.
        """
        self._paper_account_binding_store = binding_store
        self._paper_account_history_reader = reader

    def _recover_paper_account_book(
        self, summary_key: str, current: dict[str, Any], event: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        if (self._paper_account_history_reader is None
                or event.get("deployment_stage") != "paper" or not event.get("tenant_id")):
            return None
        bid = str(event.get("binding_id") or event.get("runtime_binding_id") or "")
        if not bid:
            return None
        retry = self._paper_account_retries.get((summary_key, bid))
        if retry is not None:
            if time.monotonic() < retry[1]:
                return None
        elif self._paper_account_attempts.get(summary_key) == bid:
            return None
        self._paper_account_attempts[summary_key] = bid
        recovered, transient = self._read_paper_account_book(bid, current, event)
        if transient:
            delay = (min(retry[0] * 2, _PAPER_ACCOUNT_RETRY_MAX_SECONDS)
                     if retry is not None else _PAPER_ACCOUNT_RETRY_FIRST_SECONDS)
            self._paper_account_retries[(summary_key, bid)] = (delay, time.monotonic() + delay)
            log.warning(
                "paper account recovery failed binding=%s reason=%s retry_in_seconds=%s",
                bid, (recovered or {}).get("_paper_account_recovery_error"), delay,
            )
            return recovered
        self._paper_account_retries.pop((summary_key, bid), None)
        if recovered is None and retry is not None and current.get("_paper_account_recovery_error"):
            # The retry no longer verifies this account: an empty result keeps
            # the book unavailable and withdraws the earlier published lineage.
            return {}
        return recovered

    def _read_paper_account_book(
        self, bid: str, current: dict[str, Any], event: dict[str, Any],
    ) -> tuple[Optional[dict[str, Any]], bool]:
        """One recovery attempt: (book, named failure or None; worth retrying)."""
        from services.execution.lean_runtime.paper_runtime import (
            PaperExecutionAlgorithm, paper_account_identity, verified_paper_account_lineage,
        )
        account_candidate = bool(current.get("_paper_account") or (event.get("metadata") or {}).get("paper_account"))
        reading_bindings = reading_history = False
        ids: list[str] = []
        try:
            reading_bindings = True
            binding = self._paper_account_binding_store.get_binding(bid)
            reading_bindings = False
            binding = binding if isinstance(binding, dict) else vars(binding)
            identity = paper_account_identity(binding)
            if (binding.get("binding_id") != bid
                    or any(event.get(k) != identity[k] for k in ("tenant_id", "runtime_id", "capital_pool_id"))
                    or (event.get("execution_mode") not in (None, "paper"))):
                return None, False
            reading_bindings = True
            catalog = self._paper_account_binding_store.list_by_pool(identity["capital_pool_id"])
            reading_bindings = False
            lineage = verified_paper_account_lineage(binding, catalog)
            ids = [item["binding_id"] for item in lineage]
            old_bid = current.get("binding_id")
            if (len(ids) < 2 or (old_bid and old_bid not in ids)
                    or (current and any(current.get(k) != identity[k]
                                        for k in ("tenant_id", "runtime_id", "capital_pool_id")))
                    or (current and current.get("deployment_stage") != "paper")
                    or (current.get("execution_mode") not in (None, "paper"))):
                return None, False
            account_candidate = True
            reading_history = True
            history = self._paper_account_history_reader.complete_paper_account_history(binding, catalog)
            if history.get("complete") is not True:
                raw_reason = str(history.get("reason") or "paper_account_fill_history_incomplete")
                reason = raw_reason if raw_reason.startswith("paper_account_") else "paper_account_history_owner_unavailable"
                failed: dict[str, Any] = {"_paper_account_recovery_error": reason}
                error_class = history.get("error_class")
                if isinstance(error_class, str) and error_class.strip():
                    failed["_paper_account_recovery_error_class"] = error_class.strip()
                transient = reason in _PAPER_ACCOUNT_TRANSIENT_REASONS
                if transient:
                    failed["_paper_account_verified_lineage"] = ids
                return failed, transient
            reading_history = False
            if history.get("paper_account") != identity or history.get("binding_lineage") != ids:
                raise ValueError("paper_account_history_lineage_mismatch")
            rows = history.get("events")
            if not isinstance(rows, list) or len(rows) >= 5000:
                raise ValueError("paper_account_history_page_limit")
            replay = PaperExecutionAlgorithm._replay_account_fills(
                identity, ids, rows, history.get("initial_cash"),
                pnl_snapshots=history.get("pnl_snapshots"),
                corporate_actions=history.get("corporate_actions"),
            )
            if replay._fill_count < max(int(current.get("executed_trade_count") or 0),
                                        int(current.get("ledger_fill_count") or 0)):
                raise ValueError("paper_account_projection_history_behind")
            # Reuse the normal fill fold with account-global ordinals, interleaving
            # any corporate-action adjustments in ex-date order between fills.
            folded = RuntimeSummaryProjectionStore()
            fill_rows = [
                row for row in rows
                if row.get("event_type") == "paper_fill_simulated"
            ]
            ordered_fills = sorted(
                fill_rows,
                key=lambda e: (_parse_rfc3339(e["created_at"]), e["event_id"]),
            )
            ca_events_by_id: dict[str, dict[str, Any]] = {}
            for act in history.get("corporate_actions") or []:
                if not isinstance(act, dict):
                    continue
                aid = str(act.get("action_id") or "").strip()
                eff = str(act.get("effective_date") or "").strip()
                if aid and eff and aid not in ca_events_by_id:
                    ca_meta = dict(act)
                    ca_meta.pop("ledger_fill_count", None)
                    ca_events_by_id[aid] = {
                        "event_id": f"replay-ca:{aid}",
                        "event_type": "paper_corporate_action_adjusted",
                        "created_at": f"{eff}T00:00:00+08:00",
                        "tenant_id": identity["tenant_id"],
                        "runtime_id": identity["runtime_id"],
                        "capital_pool_id": identity["capital_pool_id"],
                        "binding_id": bid,
                        "runtime_binding_id": bid,
                        "deployment_stage": "paper",
                        "metrics": {"action": "corporate_action_adjusted"},
                        "metadata": ca_meta,
                    }
            for row in rows:
                if row.get("event_type") == "paper_corporate_action_adjusted":
                    meta = row.get("metadata") or {}
                    aid = str(meta.get("action_id") or "").strip()
                    if aid and aid not in ca_events_by_id:
                        normalized_ca = _clone_json_value(row)
                        normalized_ca.update(binding_id=bid, runtime_binding_id=bid)
                        if isinstance(normalized_ca.get("metadata"), dict):
                            normalized_ca["metadata"].pop("ledger_fill_count", None)
                        ca_events_by_id[aid] = normalized_ca
            timeline: list[tuple[datetime, int, str, str, dict[str, Any]]] = []
            for aid, ca_ev in ca_events_by_id.items():
                eff = str((ca_ev.get("metadata") or {}).get("effective_date") or "").strip()
                eff_dt = _parse_rfc3339(f"{eff}T00:00:00+08:00") if eff else _parse_rfc3339(ca_ev.get("created_at"))
                if eff_dt is not None:
                    timeline.append((eff_dt, 0, aid, "ca", ca_ev))
            for ordinal, row in enumerate(ordered_fills, 1):
                normalized = _clone_json_value(row)
                normalized.update(binding_id=bid, runtime_binding_id=bid)
                normalized["metadata"]["ledger_fill_count"] = ordinal
                fill_dt = _parse_rfc3339(normalized["created_at"]) or datetime.min.replace(tzinfo=timezone.utc)
                timeline.append((fill_dt, 1, str(normalized["event_id"]), "fill", normalized))
            timeline.sort(key=lambda item: (item[0], item[1], item[2]))
            book: dict[str, Any] = {}
            for _ts, _prio, _tid, _kind, ev_item in timeline:
                book = folded.project_event(ev_item) or {}
            book.update(
                initial_cash=replay._initial_cash, ledger_cash=replay._cash,
                ledger_cash_fill_count=replay._fill_count, ledger_fill_count=replay._fill_count,
                executed_trade_count=replay._fill_count, total_trades=replay._fill_count,
                _paper_account=identity, _paper_account_lineage=ids,
                _paper_account_replayed_event_ids=[row["event_id"] for row in ordered_fills],
                _paper_account_fill_watermark=replay._fill_count,
                _applied_corporate_action_ids=list(replay._applied_corporate_action_ids),
            )
            if ordered_fills:
                book["ledger_cash_as_of"] = ordered_fills[-1]["created_at"]
            candidate = {k: book[k] for k in _PAPER_ACCOUNT_BOOK_KEYS if k in book}
            if len(json.dumps(candidate, allow_nan=False).encode("utf-8")) > 8 * 1024 * 1024:
                raise ValueError("paper_account_projection_byte_limit")
            order_reader = getattr(self._paper_account_history_reader, "paper_order_history", None)
            if callable(order_reader):
                candidate["_recovered_order_facts"] = self._recover_order_facts(
                    order_reader, binding, catalog, identity, ids, rows)
            return candidate, False
        except Exception as exc:
            # Keep the failure named and never publish the partially folded book.
            reason = str(exc) if str(exc).startswith("paper_account_") else "paper_account_history_owner_unavailable"
            transient = reading_bindings or reason in _PAPER_ACCOUNT_TRANSIENT_REASONS
            if not account_candidate:
                return None, transient
            failed = {"_paper_account_recovery_error": reason}
            if reading_history and transient:
                failed["_paper_account_verified_lineage"] = ids
            return failed, transient

    @staticmethod
    def _recover_order_facts(order_reader, binding, catalog, identity, ids, fill_rows) -> dict[str, Any]:
        """Facts from the verified lineage's own events; failures never touch the book."""
        try:
            history = order_reader(binding, catalog)
            if history.get("complete") is not True:
                out: dict[str, Any] = {"error": str(history.get("reason") or "paper_order_history_incomplete")}
                if isinstance(history.get("error_class"), str):
                    out["error_class"] = history["error_class"]
                return out
            if history.get("paper_account") != identity or history.get("binding_lineage") != ids:
                return {"error": "paper_order_history_lineage_mismatch"}
            events = [row for row in fill_rows if row.get("event_type") == "paper_fill_simulated"]
            events += [row for row in history.get("events") or [] if isinstance(row, dict)
                       and row.get("event_type") in ("order_submitted", "order_rejection")]
            facts = []
            for row in events:
                meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
                row_bid = row.get("binding_id") or row.get("runtime_binding_id")
                if (row_bid not in ids or row.get("deployment_stage") != "paper"
                        or any(row.get(k) != identity[k] for k in ("tenant_id", "runtime_id", "capital_pool_id"))
                        or any(meta.get(k, identity[k]) != identity[k] for k in ("tenant_id", "runtime_id", "capital_pool_id"))
                        or row.get("runtime_binding_id", row_bid) != row_bid
                        or meta.get("binding_id", row_bid) != row_bid):
                    continue
                facts.extend(_order_execution_observations(row))
            return {"facts": facts}
        except Exception as exc:
            return {"error": "paper_order_history_read_failed", "error_class": type(exc).__name__}

    @staticmethod
    def _merge_order_facts(current: dict[str, Any], recovered: dict[str, Any]) -> None:
        """Merge by fact identity; retained facts win and are never reordered."""
        for key in ("_paper_order_history_error", "_paper_order_history_error_class"):
            current.pop(key, None)
        if "error" in recovered:
            current["_paper_order_history_error"] = recovered["error"]
            if recovered.get("error_class"):
                current["_paper_order_history_error_class"] = recovered["error_class"]
            return
        def ident(fact: dict[str, Any]) -> tuple:
            return (fact.get("kind"), fact.get("order_id"),
                    fact.get("fill_id") if fact.get("kind") == "fill" else fact.get("event_id"))
        history = list(current.get("order_execution_observations") or [])
        seen = {ident(f) for f in history if isinstance(f, dict)}
        added = []
        for fact in recovered.get("facts") or []:
            if ident(fact) not in seen:
                seen.add(ident(fact))
                added.append(fact)
        added.sort(key=lambda f: (str(f.get("as_of") or ""), json.dumps(ident(f), default=str)))
        if added:
            current["order_execution_observations"] = history + added

    @staticmethod
    def _fill_decision_identity(
        current: dict[str, Any],
        metadata: dict[str, Any],
        fill_descriptor: dict[str, Any],
        symbol: Any,
    ) -> dict[str, str]:
        """Decision identity of the decision that produced this fill.

        The trade_decision event for the fill's instrument wins; a fill that
        reports its own ``decision_id``/``reason_code`` is the fallback.
        """
        pending = current.get("_pending_decision_by_instrument")
        if isinstance(pending, dict):
            candidates = [
                fill_descriptor.get("instrument_id"),
                f"eq:{symbol}" if isinstance(symbol, str) else None,
                f"eq:{symbol.split('.')[0]}" if isinstance(symbol, str) else None,
            ]
            for candidate in candidates:
                if candidate and isinstance(pending.get(candidate), dict):
                    return dict(pending[candidate])
        identity: dict[str, str] = {}
        decision_id = _clean_text(metadata.get("decision_id"))
        reason_code = _clean_text(metadata.get("reason_code"))
        if decision_id:
            identity["decision_id"] = decision_id
        if reason_code:
            identity["reason_code"] = reason_code
        return identity

    def project_event(self, event: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Update the runtime summary from one validated, accepted telemetry event."""
        stage = str(event.get("deployment_stage") or "").lower()
        if stage not in self._VALID_STAGES:
            return None

        summary_identity = _summary_identity(event)
        summary_key = _summary_key(event)
        if summary_identity is None or summary_key is None:
            return None
        incoming_tenant_id, runtime_id = summary_identity

        event_type = str(event.get("event_type") or "").strip()
        event_time = str(event.get("created_at") or utc_now_rfc3339())
        event_boundary_text, event_boundary_at = _strict_rfc3339(event.get("created_at"))
        metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
        metrics = event.get("metrics") if isinstance(event.get("metrics"), dict) else {}
        binding_id = str(event.get("binding_id") or event.get("runtime_binding_id") or "").strip()
        raw_trace_id = event.get("trace_id")
        trace_id = raw_trace_id.strip() if isinstance(raw_trace_id, str) else ""
        correlation_envelope = _json_safe_object(event.get("correlation_envelope"))
        if correlation_envelope is not None:
            raw_envelope_trace_id = correlation_envelope.get("trace_id")
            envelope_trace_id = (
                raw_envelope_trace_id.strip()
                if isinstance(raw_envelope_trace_id, str)
                else ""
            )
            if trace_id and envelope_trace_id and envelope_trace_id != trace_id:
                correlation_envelope = None
            elif not trace_id:
                trace_id = envelope_trace_id
        (
            binding_effective_text,
            binding_effective_at,
            binding_effective_source,
        ) = _binding_effective_boundary(metadata, event_at=event_boundary_at)
        bridge_repo = metadata.get("engine_bridge_repo")
        bridge_commit = metadata.get("engine_bridge_commit")
        bridge_path = metadata.get("engine_bridge_path")
        runtime_adapter_version = metadata.get("runtime_adapter_version")
        # A threshold-breach producer admits a derived event that just echoes
        # an existing metric value/back through ingest to prove it is
        # schema/evidence-valid before citing it as incident evidence. That
        # echo must not refresh the metric's own as-of time: doing so would
        # let a stale metric value keep looking fresh forever, because the
        # very breach it produced would re-stamp the freshness check that
        # flagged it as stale in the first place.
        is_derived_metric_echo = metadata.get("derived_from_threshold_evaluation") is True

        with self._lock:
            prior_summary = self._summaries.get(summary_key)
            current = dict(prior_summary) if isinstance(prior_summary, dict) else {}
            existing_binding = str(
                current.get("binding_id") or current.get("runtime_binding_id") or ""
            ).strip()
            # While a replacement waits for its book the recovery is not consulted: it could only
            # extend the held series with the previous binding's facts. It runs again once resolved.
            recovered_book = (
                None if isinstance(current.get(_BINDING_SWITCH_KEY), dict) and binding_id == existing_binding
                else self._recover_paper_account_book(summary_key, current, event))
            if existing_binding and not binding_id:
                return self._reject_binding_reclaim(
                    summary_key,
                    current,
                    event,
                    candidate_binding_id=binding_id,
                    reason="missing_binding_id",
                    candidate_boundary_at=binding_effective_text or event_boundary_text,
                )

            if existing_binding and binding_id and existing_binding != binding_id:
                accepted, reason = self._binding_rollover_is_newer(
                    current,
                    event,
                    candidate_binding_id=binding_id,
                    candidate_event_at=event_boundary_at,
                    candidate_effective_at=binding_effective_at,
                )
                verified_forward = (recovered_book is not None
                                    and "_paper_account" in recovered_book
                                    and existing_binding in recovered_book["_paper_account_lineage"][:-1])
                if not accepted and not verified_forward:
                    return self._reject_binding_reclaim(
                        summary_key,
                        current,
                        event,
                        candidate_binding_id=binding_id,
                        reason=reason,
                        candidate_boundary_at=binding_effective_text or event_boundary_text,
                    )

                retired_binding_ids = {
                    str(value)
                    for value in current.get("_retired_binding_ids", [])
                    if str(value).strip()
                }
                retired_binding_ids.add(existing_binding)
                current["_retired_binding_ids"] = sorted(retired_binding_ids)
                # Account facts are taken aside first; what is kept again is decided below by proof.
                prior_switch = current.get(_BINDING_SWITCH_KEY)
                prior_switch = prior_switch if isinstance(prior_switch, dict) else None
                open_now = _open_label_keys(current)
                held = {key: current.pop(key) for key in _ACCOUNT_CARRY_KEYS if key in current}
                if prior_switch is not None:
                    prior_held = prior_switch.get("held") or {}
                    since = [*(prior_held.get("_fills_since_book") or []), *(held.get("_fills_since_book") or [])]
                    open_held = _open_label_keys({**prior_held, "_fills_since_book": since})
                    held = _merge_account_facts(prior_held, held)
                    for key, rank in open_held.items():  # open on either side of the chain
                        open_now[key] = max(open_now.get(key, 0), rank)
                    _bound_label_maps(held, open_now)
                chain = list(prior_switch.get("chain") or []) if prior_switch else []
                chain.append(existing_binding)
                current.pop(_BINDING_SWITCH_KEY, None)
                # Reset old metrics, positions, and history to prevent carrying them across rollover
                keys_to_clear = [
                    "paper_account_lineage_binding_ids",
                    "pnl", "pnl_at", "pnl_binding_id", "pnl_event_id",
                    "initial_cash", "pnl_period_start_at", "pnl_currency", "quarter_equity_observations",
                    "drawdown", "drawdown_at", "drawdown_binding_id", "drawdown_event_id",
                    "sharpe_ratio", "sharpe_ratio_at", "sharpe_ratio_binding_id", "sharpe_ratio_event_id",
                    "fill_rate", "fill_rate_at", "fill_rate_binding_id", "fill_rate_event_id",
                    "fill_rate_details", "order_execution_observations",
                    "avg_slippage_bps", "avg_slippage_bps_at", "avg_slippage_bps_binding_id", "avg_slippage_bps_event_id",
                    "total_trades", "total_trades_at", "total_trades_binding_id", "total_trades_event_id",
                    "executed_trade_count", "member_virtual_books",
                    "last_fill", "_valuation_margins",
                    "_positions_by_symbol", "_marks_by_symbol", "_valuation_failure", "_valuation_attempt_at", "positions", "position_count",
                    "ledger_fill_count", "positions_status", "positions_unavailable_reason",
                    "positions_unavailable_error_class", "positions_source",
                    "ledger_cash", "ledger_cash_fill_count", "ledger_cash_as_of",
                    _pool_risk_snapshot.ACCOUNT_KEY, _pool_risk_snapshot.POLICY_KEY,
                    "_cost_by_symbol", "_cost_applied_fill_count", "_cost_pending_fills", "_cost_withheld",
                    "_currency_by_symbol", "_broker_by_symbol", "_instrument_by_key",
                    "_decision_by_key", "_pending_decision_by_instrument",
                    "last_heartbeat_at", "last_heartbeat_event_id",
                    "state", "connectivity_status", "broker_status",
                    "queue_lag_ms", "event_delivery_lag_ms", "reported_health_summary",
                    "trace_id", "correlation_envelope", "last_lifecycle_identity",
                    "recent_lifecycle_event_ids",
                    "runtime_package",
                    "retired", "retired_at", "retired_event_id",
                    "retired_binding_id",
                ]
                for key in keys_to_clear:
                    current.pop(key, None)
                for key in _PAPER_ACCOUNT_BOOK_KEYS:
                    current.pop(key, None)
                kept_book = held.get("ledger_book")
                new_account = (recovered_book or {}).get("_paper_account")
                kept_account = kept_book.get("paper_account") if isinstance(kept_book, dict) else None
                conflict = bool(kept_account and new_account and kept_account != new_account)
                incoming = metadata.get("account_facts") if event_type in _STATE_CARRIER_EVENT_TYPES else None
                kind = _facts_kind(incoming)
                if kind == "book":
                    # The ledger's own lineage proves a forward replacement; a lineage that does not
                    # contain the previous binding(s), or none at all, never reuses the old series.
                    incoming_lineage = incoming.get("binding_lineage")
                    series_proven = book_proven = (
                        not conflict
                        and isinstance(incoming_lineage, (list, tuple))
                        and all(binding in incoming_lineage for binding in chain)
                    )
                elif isinstance(held.get("ledger_book"), dict) and not conflict:
                    # A published predecessor stays pending, whatever the recovery says, until the new
                    # book proves continuity. The recovery is consulted again once that is decided.
                    series_proven = book_proven = False
                    recovered_book = None
                    self._paper_account_attempts.pop(summary_key, None)
                else:
                    series_proven = verified_forward and not conflict
                    book_proven = not conflict and (
                        verified_forward or bool(kept_account and new_account and kept_account == new_account)
                    )
                if not series_proven and (kind == "book" or conflict):
                    # No later recovery merges back anything older than this binding.
                    current["_series_floor_binding"] = binding_id
                if series_proven or book_proven:
                    for key, value in held.items():
                        if key == "ledger_book" and not book_proven:
                            continue
                        if key in _PAPER_ACCOUNT_SERIES_KEYS and not series_proven:
                            continue
                        current[key] = value
                elif kind != "book" and not conflict and isinstance(held.get("ledger_book"), dict):
                    # The book of the new binding is not here yet: keep the old facts aside, show none
                    # of them, and wait for a book (or a refusal) of the new binding.
                    current[_BINDING_SWITCH_KEY] = {
                        "chain": chain, "held": held, "heartbeat_ids": [], "heartbeat_at": None,
                        "refusal": None,
                    }

                self._set_binding_boundary(
                    current,
                    event_at_text=event_boundary_text,
                    event_at=event_boundary_at,
                    effective_at_text=binding_effective_text,
                    effective_at=binding_effective_at,
                    effective_source=binding_effective_source,
                    reset=True,
                )
            elif not existing_binding:
                self._set_binding_boundary(
                    current,
                    event_at_text=event_boundary_text,
                    event_at=event_boundary_at,
                    effective_at_text=binding_effective_text,
                    effective_at=binding_effective_at,
                    effective_source=binding_effective_source,
                    reset=True,
                )
            else:
                self._set_binding_boundary(
                    current,
                    event_at_text=event_boundary_text,
                    event_at=event_boundary_at,
                    effective_at_text=binding_effective_text,
                    effective_at=binding_effective_at,
                    effective_source=binding_effective_source,
                    reset=False,
                )

            if recovered_book is not None:
                proven_labels: dict[str, Any] = {}
                if "_paper_account" in recovered_book:
                    if isinstance(current.get("ledger_book"), dict):
                        proven_labels = {key: current.get(key) for key in _LABEL_MAP_KEYS}
                    for key in (*_PAPER_ACCOUNT_BOOK_KEYS, "_cost_withheld", "_cost_pending_fills",
                                "positions_status", "positions_unavailable_reason",
                                "positions_unavailable_error_class"):
                        current.pop(key, None)
                elif "_paper_account_recovery_error_class" not in recovered_book:
                    current.pop("_paper_account_recovery_error_class", None)
                    current.pop("positions_unavailable_error_class", None)
                recovered_book = dict(recovered_book)
                recovered_orders = recovered_book.pop("_recovered_order_facts", None)
                # Set only when the catalog verified the lineage and just the
                # history read failed transiently; positions stay unavailable.
                verified_lineage = recovered_book.pop("_paper_account_verified_lineage", None)
                current.update(recovered_book)
                _keep_proven_labels(current, proven_labels)
                current.pop("paper_account_lineage_binding_ids", None)
                if "_paper_account" in recovered_book:
                    current["paper_account_lineage_binding_ids"] = list(recovered_book["_paper_account_lineage"])
                    if recovered_orders is not None and "_paper_account" in recovered_book:
                        floor = current.get("_series_floor_binding")
                        if floor and isinstance(recovered_orders.get("facts"), list):
                            ids = list(recovered_book["_paper_account_lineage"])
                            since = ids[ids.index(floor):] if floor in ids else [binding_id]
                            recovered_orders = {**recovered_orders, "facts": [
                                f for f in recovered_orders["facts"] if f.get("binding_id") in since]}
                        self._merge_order_facts(current, recovered_orders)
                        _bound_account_series(current, event_at=event_boundary_at)
                elif verified_lineage:
                    current["paper_account_lineage_binding_ids"] = list(verified_lineage)
            # Trim before last_event_at is replaced, preserving its watermark
            # for out-of-order deliveries even when neither series appends.
            _bound_account_series(current, event_at=event_boundary_at)
            current.update(
                {
                    "id": runtime_id,
                    "runtime_id": runtime_id,
                    "runtime_binding_id": binding_id,
                    "binding_id": binding_id,
                    "deployment_stage": event.get("deployment_stage"),
                    "capital_pool_id": event.get("capital_pool_id"),
                    "artifact_id": event.get("artifact_id"),
                    "artifact_version": event.get("artifact_version"),
                    "plan_id": event.get("plan_id"),
                    "deployment_plan_id": event.get("plan_id"),
                    "persona_capital_binding_id": event.get("persona_capital_binding_id"),
                    "last_event_id": event.get("event_id"),
                    "last_event_type": event_type,
                    "last_event_at": event_time,
                    "collected_at": event_time,
                    "window": "latest",
                    "projection_source": "telemetry_ingest",
                    "projection_updated_at": utc_now_rfc3339(),
                }
            )
            if incoming_tenant_id:
                current["tenant_id"] = incoming_tenant_id
            incoming_environment = str(event.get("environment") or "").strip()
            if incoming_environment:
                current["environment"] = incoming_environment

            # A lifecycle event owns the reconciliation trace identity. Runtime
            # freshness events (especially heartbeats) may advance last_event
            # and heartbeat fields, but they cannot replace or remove that
            # identity at the consumer-compatible top level.
            is_lifecycle_identity = (
                event_type in _LIFECYCLE_IDENTITY_EVENT_TYPES
                and bool(trace_id)
            )
            if is_lifecycle_identity:
                lifecycle_identity = {
                    field: _clone_json_value(event[field])
                    for field in _LIFECYCLE_IDENTITY_FIELDS
                    if event.get(field) not in (None, "", [], {})
                }
                lifecycle_identity["trace_id"] = trace_id
                if correlation_envelope is not None:
                    lifecycle_identity["correlation_envelope"] = correlation_envelope
                current["last_lifecycle_identity"] = lifecycle_identity
                current["recent_lifecycle_event_ids"] = (
                    _append_recent_lifecycle_event_id(
                        current.get("recent_lifecycle_event_ids"),
                        event.get("event_id"),
                        limit=self._recent_lifecycle_event_limit,
                    )
                )

            preserved_identity = current.get("last_lifecycle_identity")
            if isinstance(preserved_identity, dict):
                for field in _SUMMARY_LIFECYCLE_IDENTITY_FIELDS:
                    value = preserved_identity.get(field)
                    if value not in (None, "", [], {}):
                        current[field] = _clone_json_value(value)
            else:
                if trace_id:
                    current["trace_id"] = trace_id
                if correlation_envelope is not None:
                    current["correlation_envelope"] = correlation_envelope

            if event_type == "heartbeat":
                current["last_heartbeat_at"] = event_time
                current["last_heartbeat_event_id"] = event.get("event_id")
                current["state"] = "active"
                runtime_heartbeat = (
                    metadata.get("runtime_heartbeat")
                    if isinstance(metadata.get("runtime_heartbeat"), dict)
                    else {}
                )
                connectivity_status = (
                    runtime_heartbeat.get("connectivity_status")
                    or metadata.get("connectivity_status")
                )
                broker_status = runtime_heartbeat.get("broker_status") or metadata.get("broker_status")
                queue_lag_ms = runtime_heartbeat.get("queue_lag_ms", metadata.get("queue_lag_ms"))
                event_delivery_lag_ms = runtime_heartbeat.get(
                    "event_delivery_lag_ms",
                    metadata.get("event_delivery_lag_ms"),
                )
                reported_health_summary = (
                    runtime_heartbeat.get("health_summary")
                    if isinstance(runtime_heartbeat.get("health_summary"), dict)
                    else metadata.get("reported_health_summary")
                )
                if connectivity_status is not None:
                    current["connectivity_status"] = connectivity_status
                    if connectivity_status != "connected":
                        current["state"] = "degraded"
                if broker_status is not None:
                    current["broker_status"] = broker_status
                if queue_lag_ms is not None:
                    current["queue_lag_ms"] = queue_lag_ms
                if event_delivery_lag_ms is not None:
                    current["event_delivery_lag_ms"] = event_delivery_lag_ms
                if isinstance(reported_health_summary, dict):
                    current["reported_health_summary"] = reported_health_summary
                runtime_package = metadata.get("runtime_package")
                if isinstance(runtime_package, str) and runtime_package.strip():
                    current["runtime_package"] = runtime_package.strip()
            elif event_type == "deploy_started":
                current.setdefault("state", "active")
            elif event_type == "deploy_completed":
                current["state"] = "active"
            elif event_type == RUNTIME_RETIRED_EVENT_TYPE:
                # Owner-attributed retirement: sticky for this binding
                # generation regardless of arrival order against heartbeats.
                current["retired"] = True
                current["retired_at"] = (
                    str(metadata.get("retired_at") or "").strip() or event_time
                )
                current["retired_event_id"] = event.get("event_id")
                current["retired_binding_id"] = binding_id

            if (
                current.get("retired") is True
                and str(current.get("retired_binding_id") or "") == binding_id
            ):
                current["state"] = "retired"

            metric_map = {
                "pnl": ("pnl",),
                "drawdown": ("drawdown", "drawdown_pct"),
                "sharpe_ratio": ("sharpe_ratio",),
                "avg_slippage_bps": ("avg_slippage_bps", "slippage_bps"),
                "total_trades": ("total_trades",),
            }
            for target_key, source_keys in metric_map.items():
                if is_derived_metric_echo:
                    break
                for source_key in source_keys:
                    if source_key in metrics:
                        # Per-metric as-of timestamp: a metric only carried
                        # forward by `dict.update` above (e.g. an old drawdown
                        # value untouched by a newer heartbeat-only event)
                        # must not read as fresh just because the summary's
                        # overall `last_event_at` advanced.
                        explicit_as_of = _explicit_metric_as_of(
                            event.get(f"{target_key}_as_of")
                        )
                        metric_as_of = explicit_as_of or event_time
                        previous_as_of = _parse_rfc3339(
                            current.get(f"{target_key}_at")
                        )
                        candidate_as_of = _parse_rfc3339(metric_as_of)
                        if previous_as_of is not None and (
                            candidate_as_of is None or candidate_as_of < previous_as_of
                        ):
                            # Events can arrive out of order. Compare each
                            # metric against its own as-of field so a stale
                            # pnl observation cannot overwrite pnl while an
                            # independently newer drawdown still advances.
                            break
                        current[target_key] = metrics[source_key]
                        if target_key == "pnl":
                            # Capital/window belong to this PnL observation. A
                            # later legacy observation must clear old provenance,
                            # and out-of-order observations must not replace it.
                            for field in ("initial_cash", "pnl_period_start_at", "pnl_currency"):
                                current.pop(field, None)
                                if field in metrics:
                                    current[field] = metrics[field]
                        current[f"{target_key}_at"] = metric_as_of
                        current[f"{target_key}_binding_id"] = binding_id
                        metric_event_id = str(event.get("event_id") or "").strip()
                        if metric_event_id:
                            current[f"{target_key}_event_id"] = metric_event_id
                        else:
                            current.pop(f"{target_key}_event_id", None)
                        break

            if not is_derived_metric_echo:
                facts = _order_execution_observations(event)
                if facts:
                    history = list(current.get("order_execution_observations") or [])
                    history.extend(fact for fact in facts if fact not in history)
                    current["order_execution_observations"] = history
                # Recompute from retained facts, never from a heartbeat's scalar.
                # The latest scalar remains binding-scoped; account consumers
                # use the retained series and verified public lineage instead.
                _bound_account_series(current, event_at=event_boundary_at)
                scalar_record = {**current, "runtime_id": runtime_id,
                                 "order_execution_observations": [
                                     row for row in current.get("order_execution_observations", [])
                                     if row.get("binding_id") == binding_id]}
                current.update(period_fill_rate([runtime_id], [scalar_record]))
                for field in ("fill_rate_at", "fill_rate_binding_id", "fill_rate_event_id"):
                    current.pop(field, None)
                if current["fill_rate_details"]["status"] == "known":
                    current["fill_rate_at"] = current["fill_rate_details"]["window"]["as_of"]
                    current["fill_rate_binding_id"] = binding_id
                if (
                    isinstance(prior_summary, dict)
                    and current.get("fill_rate_details") == prior_summary.get("fill_rate_details")
                ):
                    current["fill_rate_details"] = prior_summary["fill_rate_details"]

            # Keep owner valuations independently of the latest-metric view.
            # A heartbeat or rolling-window eviction must not erase an earlier
            # quarterly decline. Conflicts at the same boundary are retained so
            # the consumer can fail closed rather than pick arrival order.
            observation = None
            if event_type == "pnl_snapshot" and not is_derived_metric_echo:
                observation = quarter_equity_observation(
                    metrics, metadata,
                    as_of=event.get("pnl_as_of") or metrics.get("pnl_as_of")
                    or metadata.get("valuation_as_of"),
                )
                if observation["status"] == "unknown" and not observation.get("as_of"):
                    # Date an admission failure without inventing a valuation
                    # time or letting undated legacy data poison every quarter.
                    observation["as_of"] = event_time
            perf_observation = metadata.get("performance_telemetry")
            if event_type in _STATE_CARRIER_EVENT_TYPES and isinstance(perf_observation, dict):
                if perf_observation.get("status") in ("marks_unavailable", "invalid_ledger", "invalid_drawdown_series"):
                    _, attempted_at = _strict_rfc3339(perf_observation.get("attempted_at"))
                    attempted_at = attempted_at or event_boundary_at
                    if attempted_at is not None and event_boundary_at is not None:
                        attempted_at = min(attempted_at, event_boundary_at)
                    observation = {
                        "schema_version": "quarter_equity.v1", "status": "unknown",
                        "reason": perf_observation["status"],
                        "as_of": attempted_at.isoformat().replace("+00:00", "Z") if attempted_at else event_time,
                    }
            if observation is not None:
                observation.update({"runtime_id": runtime_id, "binding_id": binding_id,
                                    "event_id": event.get("event_id")})
                history = list(current.get("quarter_equity_observations") or [])
                semantic = {k: v for k, v in observation.items() if k != "event_id"}
                if not any({k: v for k, v in prior.items() if k != "event_id"} == semantic for prior in history):
                    history.append(observation)
                history.sort(key=lambda item: str(item.get("as_of") or ""))
                current["quarter_equity_observations"] = history

            _bound_account_series(current, event_at=event_boundary_at)

            rebuild_positions_needed = (
                isinstance(current.get("_positions_by_symbol"), dict)
                and bool(current.get("_positions_by_symbol"))
                and not isinstance(current.get("positions"), list)
            )
            if event_type in ("pnl_snapshot", "drawdown_snapshot") and not is_derived_metric_echo:
                reported_fill_count = metrics.get("fill_count")
                if (
                    isinstance(reported_fill_count, int)
                    and not isinstance(reported_fill_count, bool)
                    and reported_fill_count >= 0
                ):
                    # Ledger fill counts only grow within a binding generation.
                    current["ledger_fill_count"] = max(
                        int(current.get("ledger_fill_count") or 0),
                        reported_fill_count,
                    )
                    rebuild_positions_needed = True

            # Surface executed paper fills so trade activity is visible end-to-end.
            # ``bracket_order_logged`` only records order intent and must never
            # inflate fill counts or positions.  Only the simulated-fill event
            # proves that the paper ledger actually changed.
            if event_type == "trade_decision":
                decided_instrument, decided_identity = _trade_decision_identity(
                    metadata
                )
                if decided_instrument and decided_identity:
                    pending_decisions = current.get(
                        "_pending_decision_by_instrument"
                    )
                    pending_decisions = (
                        dict(pending_decisions)
                        if isinstance(pending_decisions, dict)
                        else {}
                    )
                    pending_decisions[decided_instrument] = decided_identity
                    current["_pending_decision_by_instrument"] = pending_decisions

            replayed_fill = event.get("event_id") in current.get("_paper_account_replayed_event_ids", [])
            fill_account_mismatch = False
            if event_type == "paper_fill_simulated" and not replayed_fill:
                if current.get("_paper_account"):
                    if metadata.get("paper_account") != current["_paper_account"]:
                        fill_account_mismatch = True
                        current["_paper_account_recovery_error"] = "paper_account_fill_account_mismatch"
                    else:
                        count = metadata.get("ledger_fill_count")
                        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                            current["ledger_fill_count"] = max(int(current.get("ledger_fill_count") or 0), count)
                            watermark = int(current.get("_paper_account_fill_watermark") or 0)
                            pending_counts = set(current.get("_paper_account_pending_fill_counts") or [])
                            replayed_fill = count <= watermark or count in pending_counts
                            if not replayed_fill:
                                pending_counts.add(count)
                                while watermark + 1 in pending_counts:
                                    watermark += 1
                                    pending_counts.remove(watermark)
                                if len(pending_counts) > _MAX_PENDING_COST_FILLS:
                                    current["_paper_account_recovery_error"] = "paper_account_projection_pending_limit"
                                current["_paper_account_fill_watermark"] = watermark
                                current["_paper_account_pending_fill_counts"] = sorted(pending_counts)[:_MAX_PENDING_COST_FILLS]
                        else:
                            current["_paper_account_recovery_error"] = "paper_account_committed_fill_sequence_gap"
                elif metadata.get("paper_account") is not None:
                    if _fill_paper_account_mismatch(current, metadata.get("paper_account")):
                        fill_account_mismatch = True
                        current["_paper_account_recovery_error"] = "paper_account_fill_account_mismatch"
            recovery_error = current.get("_paper_account_recovery_error")
            published_book_for_fill = (
                bool(recovery_error)
                and recovery_error not in _FILL_VALIDATION_ERRORS
                and isinstance(current.get("ledger_book"), dict)
                and not self._book_superseded(current)
            )
            allow_fill_facts = (
                event_type == "paper_fill_simulated"
                and not replayed_fill
                and not fill_account_mismatch
                and (not recovery_error or published_book_for_fill)
            )
            allow_fill_recompute = allow_fill_facts and not recovery_error
            if allow_fill_facts:
                symbol = metadata.get("symbol") or metrics.get("symbol")
                fill_qty = metrics.get("fill_quantity")
                fill_price = metrics.get("fill_price")
                pos_key, fill_descriptor = _fill_instrument_descriptor(
                    metadata, symbol
                )
                fill_multiplier = float(fill_descriptor.get("multiplier") or 1.0)
                fill_cost = _fill_recognized_cost(
                    metadata, kind=fill_descriptor.get("kind")
                )
                raw_lfc = metadata.get("ledger_fill_count")
                usable_lfc = (
                    isinstance(raw_lfc, int)
                    and not isinstance(raw_lfc, bool)
                    and raw_lfc >= 1
                )
                applied_lfc = int(current.get("_cost_applied_fill_count") or 0)
                raw_pending = current.get("_cost_pending_fills")
                pending_fills: dict[str, dict[str, Any]] = (
                    dict(raw_pending) if isinstance(raw_pending, dict) else {}
                )
                # A fill is counted once by its identity (event id, and the ledger fill sequence when it
                # has one), whatever the cost state is. A summary that predates the identity list is
                # seeded once from the fills its cost state already applied.
                counted_list = current.get("_counted_fill_ids")
                through = current.get("_counted_fill_through")
                if not isinstance(counted_list, list) or not isinstance(through, int):
                    counted_list = [*(counted_list if isinstance(counted_list, list) else []),
                                    *(i["event_id"] for i in (current.get("_book_fill_log") or [])
                                      if isinstance(i, dict) and i.get("event_id"))]
                    through = applied_lfc
                    bits = 0
                    for k in pending_fills:
                        if str(k).isdigit() and 0 < int(k) - through <= _COUNTED_FILL_WINDOW:
                            bits |= 1 << (int(k) - through - 1)
                else:
                    bits = _fill_bits(current)
                fill_event_id = str(event.get("event_id") or "").strip()
                # A number beyond the window is identified by its event id only; no gap is ever marked.
                offset = raw_lfc - through if usable_lfc else 0
                in_window = 0 < offset <= _COUNTED_FILL_WINDOW
                is_duplicate_lfc = (fill_event_id in set(counted_list) if fill_event_id else False) or (
                    usable_lfc and (offset <= 0 or (in_window and bool(bits >> (offset - 1) & 1))))
                max_counted_lfc = through + bits.bit_length()
                if not is_duplicate_lfc:
                    if in_window:
                        bits |= 1 << (offset - 1)
                    through, bits = _advance_fill_sequence(through, bits)
                    current["_counted_fill_ids"] = (
                        [*counted_list, fill_event_id] if fill_event_id else counted_list)[-_COUNTED_FILL_IDS_LIMIT:]
                    current["_counted_fill_through"] = through
                    current["_counted_fill_ahead"] = format(bits, "x")
                    if allow_fill_recompute:
                        if "_book_fill_log" not in current:
                            current["_book_fill_log_complete"] = int(
                                current.get("executed_trade_count") or 0
                            ) == 0
                        # The paper ledger's cash after this fill, kept so readers
                        # (the expression-layer inputs) can size against published
                        # truth. The highest ledger fill count wins, so a late or
                        # replayed fill cannot move cash backwards.
                        raw_cash = metadata.get("ledger_cash")
                        usable_fill_cash = (
                            usable_lfc
                            and isinstance(raw_cash, (int, float))
                            and not isinstance(raw_cash, bool)
                            and math.isfinite(float(raw_cash))
                        )
                        if (
                            usable_fill_cash
                            and raw_lfc >= int(current.get("ledger_cash_fill_count") or 0)
                        ):
                            current["ledger_cash"] = float(raw_cash)
                            current["ledger_cash_fill_count"] = raw_lfc
                            current["ledger_cash_as_of"] = event_time
                    elif current.get("_book_fill_log_complete") is True:
                        current["_book_fill_log_complete"] = False
                    trade_count = int(current.get("executed_trade_count") or 0) + 1
                    current["executed_trade_count"] = trade_count
                    # total_trades may also arrive via metrics; the executed counter is
                    # authoritative for paper fills and must not regress below it.
                    current["total_trades"] = max(
                        int(current.get("total_trades") or 0), trade_count
                    )
                    usable_symbol = isinstance(symbol, str) and bool(symbol.strip())
                    usable_qty = (
                        isinstance(fill_qty, (int, float))
                        and not isinstance(fill_qty, bool)
                        and math.isfinite(float(fill_qty))
                        and float(fill_qty) != 0.0
                    )
                    usable_price = (
                        isinstance(fill_price, (int, float))
                        and not isinstance(fill_price, bool)
                        and math.isfinite(float(fill_price))
                        and float(fill_price) > 0.0
                    )
                    if allow_fill_recompute and current.get("_book_fill_log_complete") is True:
                        fill_log = list(current.get("_book_fill_log") or [])
                        if len(fill_log) >= _MAX_BOOK_FILL_LOG:
                            current["_book_fill_log_complete"] = False
                        else:
                            fill_ev_id = str(event.get("event_id") or "")
                            already_logged = any(
                                (fill_ev_id and item.get("event_id") == fill_ev_id)
                                or (usable_lfc and item.get("lfc") == raw_lfc)
                                for item in fill_log
                                if isinstance(item, dict)
                            )
                            if not already_logged:
                                fill_log.append(
                                    {
                                        "event_id": fill_ev_id,
                                        "created_at": event_time,
                                        "symbol": pos_key,
                                        "quantity": (
                                            float(fill_qty)
                                            if isinstance(fill_qty, (int, float))
                                            and not isinstance(fill_qty, bool)
                                            and math.isfinite(float(fill_qty))
                                            else None
                                        ),
                                        "price": float(fill_price) if usable_price else None,
                                        "multiplier": fill_multiplier,
                                        "cost": fill_cost,
                                        "kind": fill_descriptor.get("kind"),
                                        "lfc": raw_lfc if usable_lfc else None,
                                        "cash": float(raw_cash) if usable_fill_cash else None,
                                    }
                                )
                            current["_book_fill_log"] = fill_log
                    if symbol is not None:
                        if not usable_lfc or raw_lfc >= max_counted_lfc:
                            current["last_fill"] = {
                                "symbol": symbol,
                                **(
                                    {"instrument_id": fill_descriptor["instrument_id"]}
                                    if fill_descriptor.get("instrument_id")
                                    else {}
                                ),
                                "quantity": fill_qty,
                                "fill_price": fill_price,
                                "action": metrics.get("action"),
                                "submitted_to_broker": bool(
                                    metrics.get("submitted_to_broker")
                                ),
                                "at": event_time,
                            }
                        if usable_symbol:
                            book = current.get("ledger_book")
                            if usable_lfc and usable_qty:
                                if (
                                    not _book_lists_positions(current)
                                    and not isinstance(current.get(_BINDING_SWITCH_KEY), dict)
                                    and (not isinstance(book, dict) or _PRE_BOOK_OPEN_QTY_KEY in current)
                                ):
                                    _update_pre_book_open_qty(current, pos_key, float(fill_qty))
                                if isinstance(book, dict) or isinstance(current.get(_BINDING_SWITCH_KEY), dict):
                                    # Which rows are open now, for the label bound.
                                    seen = int(((book or {}).get("account_facts") or {}).get("fill_count") or 0)
                                    since = [f for f in current.get("_fills_since_book") or [] if f[0] > seen]
                                    if raw_lfc > seen:
                                        since.append([raw_lfc, pos_key, float(fill_qty)])
                                    current["_fills_since_book"] = since[-_COUNTED_FILL_IDS_LIMIT:]
                            raw_currency = metadata.get("currency")
                            if isinstance(raw_currency, str) and raw_currency.strip():
                                current["_currency_by_symbol"] = _newest_put(
                                    current.get("_currency_by_symbol"), pos_key, raw_currency.strip())
                            raw_broker = metadata.get("broker")
                            if isinstance(raw_broker, str) and raw_broker.strip():
                                current["_broker_by_symbol"] = _newest_put(
                                    current.get("_broker_by_symbol"), pos_key, raw_broker.strip())
                            fill_identity = self._fill_decision_identity(
                                current, metadata, fill_descriptor, symbol
                            )
                            if fill_identity:
                                current["_decision_by_key"] = _newest_put(
                                    current.get("_decision_by_key"), pos_key, fill_identity)
                            if fill_descriptor.get("instrument_id"):
                                current["_instrument_by_key"] = _newest_put(
                                    current.get("_instrument_by_key"), pos_key, dict(fill_descriptor))
                        if allow_fill_recompute:
                            positions = current.get("_positions_by_symbol")
                            positions = (
                                dict(positions)
                                if isinstance(positions, dict)
                                else {}
                            )
                            if isinstance(fill_qty, (int, float)) and not isinstance(
                                fill_qty, bool
                            ):
                                positions[pos_key] = float(
                                    positions.get(pos_key, 0.0)
                                ) + float(fill_qty)
                            current["_positions_by_symbol"] = positions

                    if allow_fill_recompute:

                        if (
                            not current.get("_cost_withheld")
                            and usable_lfc
                            and usable_symbol
                            and usable_qty
                            and usable_price
                        ):
                            cost_by_symbol = current.get("_cost_by_symbol")
                            if not isinstance(cost_by_symbol, dict):
                                cost_by_symbol = {}
                            else:
                                cost_by_symbol = dict(cost_by_symbol)
                            if raw_lfc == applied_lfc + 1:
                                cost_by_symbol[pos_key] = _fold_symbol_cost(
                                    cost_by_symbol.get(pos_key),
                                    float(fill_qty),
                                    float(fill_price),
                                    fill_multiplier,
                                    fill_cost,
                                    fill_descriptor.get("kind"),
                                )
                                applied_lfc += 1
                                while str(applied_lfc + 1) in pending_fills:
                                    next_fill = pending_fills.pop(str(applied_lfc + 1))
                                    next_sym = str(next_fill["symbol"])
                                    cost_by_symbol[next_sym] = _fold_symbol_cost(
                                        cost_by_symbol.get(next_sym),
                                        float(next_fill["quantity"]),
                                        float(next_fill["price"]),
                                        float(next_fill.get("multiplier") or 1.0),
                                        next_fill.get("cost"),
                                        next_fill.get("kind"),
                                    )
                                    applied_lfc += 1
                                current["_cost_by_symbol"] = cost_by_symbol
                                current["_cost_applied_fill_count"] = applied_lfc
                                if pending_fills:
                                    current["_cost_pending_fills"] = pending_fills
                                else:
                                    current.pop("_cost_pending_fills", None)
                            else:
                                if len(pending_fills) >= _MAX_PENDING_COST_FILLS:
                                    _withhold_cost(current)
                                else:
                                    pending_fills[str(raw_lfc)] = {
                                        "symbol": pos_key,
                                        "quantity": float(fill_qty),
                                        "price": float(fill_price),
                                        "multiplier": fill_multiplier,
                                        "cost": fill_cost,
                                        "kind": fill_descriptor.get("kind"),
                                    }
                                    current["_cost_pending_fills"] = pending_fills
                                    current["_cost_by_symbol"] = cost_by_symbol
                                    current["_cost_applied_fill_count"] = applied_lfc
                        else:
                            _withhold_cost(current)

                        if current.get("_corporate_action_log"):
                            _recompute_book_with_corporate_actions(current)
                            rebuild_positions_needed = True

                    if symbol is not None:
                        rebuild_positions_needed = True

            # Counterfactual grading rows never touch fills, positions or cost
            # basis: they are an append-only set keyed (decision_id,
            # instrument_id), so a redelivery overwrites itself.
            if event_type == PERSONA_INSTRUMENT_COUNTERFACTUAL_EVENT_TYPE:
                decision_key = metadata.get("decision_id")
                instrument_key = metadata.get("instrument_id")
                if (
                    isinstance(decision_key, str)
                    and decision_key.strip()
                    and isinstance(instrument_key, str)
                    and instrument_key.strip()
                ):
                    rows = {
                        f"{r['decision_id']}|{r['instrument_id']}": r
                        for r in current.get("instrument_counterfactuals") or []
                    }
                    row = {k: metadata.get(k) for k in _COUNTERFACTUAL_ROW_FIELDS}
                    row["decision_id"] = decision_key.strip()
                    row["instrument_id"] = instrument_key.strip()
                    row["event_id"] = event.get("event_id")
                    row["observed_at"] = event.get("created_at")
                    rows[f"{row['decision_id']}|{row['instrument_id']}"] = row
                    ordered = sorted(rows)[-_MAX_INSTRUMENT_COUNTERFACTUAL_ROWS:]
                    current["instrument_counterfactuals"] = [rows[k] for k in ordered]

            # Expiry settlement closes a stock-future position at the final
            # settlement price. It is not a fill (the ledger fill count does not
            # move), so it only zeroes that contract's quantity and books the
            # realized PnL the ledger computed with the contract multiplier.
            if event_type == "paper_futures_settled":
                settled_id = metadata.get("instrument_id")
                if isinstance(settled_id, str) and settled_id.strip():
                    settled_key = settled_id.strip()
                    positions = current.get("_positions_by_symbol")
                    cost_by_symbol = current.get("_cost_by_symbol")
                    event_id = str(event.get("event_id") or "")
                    if isinstance(positions, dict) and settled_key in positions:
                        already = False
                        if isinstance(cost_by_symbol, dict):
                            prior = cost_by_symbol.get(settled_key)
                            already = bool(
                                event_id
                                and isinstance(prior, dict)
                                and event_id in (prior.get("settled_event_ids") or [])
                            )
                        if not already:
                            positions = dict(positions)
                            positions[settled_key] = 0.0
                            current["_positions_by_symbol"] = positions
                            realized_delta = _finite_number(metadata.get("realized_pnl"))
                            if (
                                isinstance(cost_by_symbol, dict)
                                and not current.get("_cost_withheld")
                                and realized_delta is not None
                            ):
                                cost_by_symbol = dict(cost_by_symbol)
                                prior = cost_by_symbol.get(settled_key) or {}
                                settle_cost = _fill_recognized_cost(
                                    metadata, kind="stock_future"
                                )
                                settle_known = (
                                    _entry_costs_known(prior, "stock_future")
                                    and settle_cost is not None
                                )
                                cost_by_symbol[settled_key] = {
                                    "quantity": 0.0,
                                    "average_price": None,
                                    "realized_pnl": float(prior.get("realized_pnl") or 0.0)
                                    + realized_delta,
                                    "costs": float(prior.get("costs") or 0.0)
                                    + (settle_cost if settle_known else 0.0),
                                    "costs_known": settle_known,
                                    "settled_event_ids": [
                                        *(prior.get("settled_event_ids") or []),
                                        *([event_id] if event_id else []),
                                    ],
                                }
                                current["_cost_by_symbol"] = cost_by_symbol
                            else:
                                _withhold_cost(current)
                            if current.get("_book_fill_log_complete") is True:
                                fut_log = list(current.get("_futures_settlement_log") or [])
                                if not any(
                                    event_id and item.get("event_id") == event_id
                                    for item in fut_log
                                    if isinstance(item, dict)
                                ):
                                    fut_log.append(
                                        {
                                            "event_id": event_id,
                                            "created_at": event_time,
                                            "instrument_id": settled_key,
                                            "realized_pnl": realized_delta,
                                            "cost": _fill_recognized_cost(
                                                metadata, kind="stock_future"
                                            ),
                                        }
                                    )
                                    current["_futures_settlement_log"] = fut_log
                            if current.get("_corporate_action_log"):
                                _recompute_book_with_corporate_actions(current)
                            rebuild_positions_needed = True

            # Corporate action adjustment rescales held cash_share quantities,
            # average cost, and pre-ex-date marks idempotently by action_id without
            # incrementing the ledger fill count, strictly respecting the causal
            # fill-count / ex-date boundary even under reordered or delayed delivery.
            if event_type == "paper_corporate_action_adjusted":
                ca_kind = _clean_text(metadata.get("kind"))
                if ca_kind in (None, "cash_share"):
                    from services.execution.lean_runtime.paper_runtime import (
                        validate_corporate_action_row,
                    )

                    validated_ca, _ca_err = validate_corporate_action_row(metadata)
                    if validated_ca is not None:
                        aid = validated_ca["action_id"]
                        raw_ca_lfc = metadata.get("ledger_fill_count")
                        ca_lfc = (
                            raw_ca_lfc
                            if isinstance(raw_ca_lfc, int)
                            and not isinstance(raw_ca_lfc, bool)
                            and raw_ca_lfc >= 0
                            else None
                        )
                        ledger_committed = metadata.get("ledger_committed") is True
                        if ledger_committed and ca_lfc is not None:
                            current["ledger_fill_count"] = max(
                                int(current.get("ledger_fill_count") or 0), ca_lfc
                            )
                        ca_log = dict(current.get("_corporate_action_log") or {})
                        if aid not in ca_log:
                            if len(ca_log) >= _MAX_CORPORATE_ACTION_LOG:
                                current["_corporate_action_order_error"] = (
                                    "corporate_action_log_limit_exceeded"
                                )
                            else:
                                ca_log[aid] = {
                                    "validated": validated_ca,
                                    "event_id": str(event.get("event_id") or ""),
                                    "created_at": event_time,
                                    "symbol_hint": _clean_text(metadata.get("symbol")),
                                    "lfc": ca_lfc,
                                    "ledger_cash": _finite_number(metadata.get("ledger_cash")),
                                    "ledger_committed": ledger_committed,
                                }
                                current["_corporate_action_log"] = ca_log
                        if current.get("_corporate_action_order_error") != "corporate_action_log_limit_exceeded":
                            _recompute_book_with_corporate_actions(current)
                        rebuild_positions_needed = True

            # The producer reports a failed/expired valuation attempt through its
            # heartbeat performance_telemetry. Only its own attempt time orders
            # it; a heartbeat never refreshes a mark, it can only withdraw one.
            member_books = metadata.get("member_virtual_books")
            if isinstance(member_books, list) and event_type in (_STATE_CARRIER_EVENT_TYPES | {"signal_generation"}):
                safe_books = _json_safe_object({"books": member_books})
                if safe_books is not None:
                    current["member_virtual_books"] = safe_books["books"]
            account_facts = metadata.get("account_facts")
            switch = current.get(_BINDING_SWITCH_KEY)
            switch_was_pending = isinstance(switch, dict)
            if switch_was_pending:
                # Heartbeat is liveness only: the book arrives on a runtime_state_snapshot, which is
                # sent only on change. A heartbeat is only a clock for the bounded wait.
                switch = dict(switch)
                carried = account_facts if event_type in _STATE_CARRIER_EVENT_TYPES else None
                facts_kind = _facts_kind(carried)
                if event_type == "heartbeat":
                    heartbeat_id = str(event.get("event_id") or "").strip()
                    heartbeat_ids = list(switch.get("heartbeat_ids") or [])
                    last_at = switch.get("heartbeat_at")
                    if heartbeat_id and heartbeat_id not in heartbeat_ids and (
                        last_at is None or _later_than(event_time, last_at)
                    ):
                        switch["heartbeat_ids"] = [*heartbeat_ids, heartbeat_id][-_BINDING_SWITCH_HEARTBEATS:]
                        switch["heartbeat_at"] = event_time
                if facts_kind != "none" and switch.get("facts_at") and _later_than(switch["facts_at"], event_time):
                    # Older than the state fact already applied: it neither resolves the wait nor is stored,
                    # so a delayed book or unsaved snapshot never hides a newer refusal.
                    account_facts, facts_kind = None, "none"
                if facts_kind in ("refusal", "unsaved"):
                    switch["facts_at"] = event_time
                    switch["refusal"] = carried["unavailable_reason"] if facts_kind == "refusal" else None
                if facts_kind == "book":
                    lineage = carried.get("binding_lineage")
                    proven = isinstance(lineage, (list, tuple)) and all(
                        binding in lineage for binding in switch.get("chain") or []
                    )
                    current.pop(_BINDING_SWITCH_KEY, None)
                    if proven:
                        own = {key: current.pop(key) for key in _ACCOUNT_CARRY_KEYS if key in current}
                        held_facts = switch.get("held") or {}
                        current.update(_merge_account_facts(held_facts, own))
                    else:
                        current["_series_floor_binding"] = binding_id
                else:
                    current[_BINDING_SWITCH_KEY] = switch
                rebuild_positions_needed = True
            if event_type in _STATE_CARRIER_EVENT_TYPES and isinstance(account_facts, dict):
                account = {
                    "tenant_id": incoming_tenant_id, "runtime_id": runtime_id,
                    "capital_pool_id": str(event.get("capital_pool_id") or "").strip(),
                    "deployment_mode": stage,
                }
                _store_ledger_book(
                    current, account_facts, event_time=event_time, binding_id=binding_id,
                    paper_account=account if stage == "paper" and all(account.values()) else None,
                )
                af_fill_count = account_facts.get("fill_count")
                if (
                    isinstance(af_fill_count, int)
                    and not isinstance(af_fill_count, bool)
                    and af_fill_count >= 0
                ):
                    current["ledger_fill_count"] = max(
                        int(current.get("ledger_fill_count") or 0),
                        af_fill_count,
                    )
                    rebuild_positions_needed = True
            perf = metadata.get("performance_telemetry")
            if event_type in _STATE_CARRIER_EVENT_TYPES and isinstance(perf, dict):
                # The heartbeat reports the same authoritative ledger fill_count
                # even when the performance sample is unchanged and no new
                # pnl/drawdown snapshot is emitted (e.g. a flat book that was
                # closed before this projection learned fill counts).
                hb_fill_count = perf.get("fill_count")
                if (
                    isinstance(hb_fill_count, int)
                    and not isinstance(hb_fill_count, bool)
                    and hb_fill_count >= 0
                ):
                    current["ledger_fill_count"] = max(
                        int(current.get("ledger_fill_count") or 0),
                        hb_fill_count,
                    )
                    rebuild_positions_needed = True
                perf_diag = (
                    perf.get("diagnostic")
                    if isinstance(perf.get("diagnostic"), dict)
                    else {}
                )
                perf_status = str(perf.get("status") or perf_diag.get("status") or "")
                _, attempted_at = _strict_rfc3339(
                    perf.get("attempted_at") or perf_diag.get("attempted_at")
                )
                if (
                    attempted_at is not None
                    and event_boundary_at is not None
                    and attempted_at > event_boundary_at
                ):
                    attempted_at = event_boundary_at
                attempted_at = attempted_at or event_boundary_at
                prior = current.get("_valuation_failure")
                prior_at = _parse_rfc3339(current.get("_valuation_attempt_at"))
                if attempted_at is not None and (prior_at is None or attempted_at >= prior_at):
                    current["_valuation_attempt_at"] = attempted_at.isoformat().replace("+00:00", "Z")
                    if perf_status in (
                        "marks_unavailable",
                        "invalid_ledger",
                        "invalid_drawdown_series",
                    ):
                        missing = (
                            perf.get("missing_symbols")
                            if "missing_symbols" in perf
                            else perf_diag.get("missing_symbols")
                        )
                        current["_valuation_failure"] = {
                            "status": perf_status,
                            "code": str(
                                perf.get("code")
                                or perf_diag.get("code")
                                or perf_status
                            ),
                            "at": attempted_at.isoformat().replace("+00:00", "Z"),
                            "symbols": sorted(str(x) for x in missing)
                            if isinstance(missing, list)
                            else [],
                        }
                        rebuild_positions_needed = True
                    elif perf_status in ("valued", "unchanged", "emitted") and prior is not None:
                        current.pop("_valuation_failure", None)
                        rebuild_positions_needed = True

            # Producer valuation snapshots carry the actual quote marks. Each
            # mark keeps its own quote as-of (never the event/heartbeat time)
            # and only advances per symbol, so replays and out-of-order
            # events cannot regress or refresh an accepted mark.
            position_facts = metadata.get("position_facts")
            if (
                event_type in ("pnl_snapshot", "drawdown_snapshot")
                and not is_derived_metric_echo
                and isinstance(position_facts, list)
            ):
                _, valued_at = _strict_rfc3339(metadata.get("valuation_as_of"))
                valued_at = valued_at or event_boundary_at
                kept = current.get("_valuation_margins")
                kept_at = _parse_rfc3339(kept.get("as_of")) if isinstance(kept, dict) else None
                if valued_at is not None and (kept_at is None or valued_at >= kept_at or kept.get("binding_id") != binding_id):
                    margin_rows = {}
                    for fact in position_facts:
                        margin = _finite_number(fact.get("initial_margin_reserved")) if isinstance(fact, dict) else None
                        if margin is not None and margin >= 0.0 and isinstance(fact.get("symbol"), str):
                            margin_rows[fact["symbol"]] = margin
                    current["_valuation_margins"] = {
                        "as_of": valued_at.isoformat().replace("+00:00", "Z"),
                        "binding_id": binding_id, "rows": margin_rows,
                    }
                    rebuild_positions_needed = True

            mark_refs = metadata.get("mark_refs")
            if (
                event_type in ("pnl_snapshot", "drawdown_snapshot")
                and not is_derived_metric_echo
                and isinstance(mark_refs, list)
            ):
                marks = current.get("_marks_by_symbol")
                marks = dict(marks) if isinstance(marks, dict) else {}
                changed = False
                valid_ref_seen = False
                for ref in mark_refs:
                    if not isinstance(ref, dict):
                        continue
                    ref_symbol = ref.get("symbol")
                    price = _finite_number(ref.get("price"))
                    source_ref = ref.get("source_ref")
                    action_ids = ref.get("adjusted_action_ids", [])
                    ref_as_of_text, ref_as_of = _strict_rfc3339(ref.get("as_of"))
                    if (
                        not isinstance(ref_symbol, str)
                        or not ref_symbol.strip()
                        or price is None
                        or price <= 0
                        or not isinstance(source_ref, str)
                        or not source_ref.strip()
                        or ref_as_of is None
                        or not isinstance(action_ids, list)
                        or any(not isinstance(aid, str) or not aid.strip() for aid in action_ids)
                    ):
                        continue
                    # Both the runtime and the local corporate action replay use
                    # the same per-quote record of units already applied.
                    adjusted = dict.fromkeys(action_ids)
                    (
                        obs_text,
                        obs_dt,
                        lineage_obj,
                        calendar_obj,
                        has_malformed_prov,
                    ) = _extract_mark_ref_provenance(ref)
                    quote_currency = ref.get("quote_currency")
                    cand_currency = (
                        quote_currency.strip()
                        if isinstance(quote_currency, str) and quote_currency.strip()
                        else ""
                    )
                    previous = marks.get(ref_symbol)
                    if isinstance(previous, dict) and str(previous.get("binding_id") or "") == binding_id:
                        previous_as_of = _parse_rfc3339(previous.get("as_of"))
                        if previous_as_of is not None:
                            if ref_as_of < previous_as_of:
                                continue
                            if ref_as_of == previous_as_of:
                                prior_ids = set(previous.get("_adjusted_action_ids") or [])
                                # At one quote time only a strict extension of
                                # the applied actions justifies another price.
                                if not prior_ids.issubset(adjusted):
                                    continue
                                new_units = len(adjusted) > len(prior_ids)
                                prev_price = _finite_number(previous.get("price"))
                                prev_source_ref = str(previous.get("source_ref") or "").strip()
                                prev_currency = str(previous.get("quote_currency") or "").strip()
                                if (
                                    prev_price is None
                                    or (not new_units and round(price, 8) != round(prev_price, 8))
                                    or source_ref.strip() != prev_source_ref
                                    or (
                                        prev_currency
                                        and cand_currency
                                        and cand_currency != prev_currency
                                    )
                                    or has_malformed_prov
                                ):
                                    continue
                                _, prev_obs_dt = _strict_rfc3339(previous.get("observed_at"))
                                prev_lineage = (
                                    previous.get("lineage")
                                    if isinstance(previous.get("lineage"), dict)
                                    and previous.get("lineage")
                                    else None
                                )
                                prev_calendar = (
                                    previous.get("calendar_evidence")
                                    if isinstance(previous.get("calendar_evidence"), dict)
                                    and previous.get("calendar_evidence")
                                    else None
                                )
                                if prev_obs_dt is not None and (
                                    obs_dt is None or obs_dt < prev_obs_dt
                                ):
                                    continue
                                if prev_lineage is not None and lineage_obj is None:
                                    continue
                                if prev_calendar is not None and calendar_obj is None:
                                    continue
                                check_dt = obs_dt or event_boundary_at or ref_as_of
                                if (
                                    is_taiwan_symbol(ref_symbol)
                                    and (
                                        obs_text is not None
                                        or lineage_obj is not None
                                        or calendar_obj is not None
                                    )
                                    and not is_portfolio_mark_fresh(
                                        symbol=ref_symbol,
                                        mark_as_of=ref_as_of,
                                        now_dt=check_dt,
                                        max_mark_age_seconds=172800.0,
                                        observed_at=obs_text,
                                        lineage=lineage_obj,
                                        calendar_evidence=calendar_obj,
                                    )
                                ):
                                    continue
                                enriched = dict(previous)
                                enriched.pop("provenance_invalid", None)
                                if new_units:
                                    enriched["price"] = price
                                    enriched["_adjusted_action_ids"] = list(adjusted)
                                if cand_currency and not prev_currency:
                                    enriched["quote_currency"] = cand_currency
                                if obs_text is not None:
                                    enriched["observed_at"] = obs_text
                                if lineage_obj is not None:
                                    enriched["lineage"] = lineage_obj
                                if calendar_obj is not None:
                                    enriched["calendar_evidence"] = calendar_obj
                                if enriched != previous:
                                    marks[ref_symbol] = enriched
                                    changed = True
                                valid_ref_seen = True
                                continue
                    entry: dict[str, Any] = {
                        "price": price,
                        "as_of": ref_as_of_text,
                        "source_ref": source_ref,
                        "binding_id": binding_id,
                    }
                    if cand_currency:
                        entry["quote_currency"] = cand_currency
                    if obs_text is not None:
                        entry["observed_at"] = obs_text
                    if lineage_obj is not None:
                        entry["lineage"] = lineage_obj
                    if calendar_obj is not None:
                        entry["calendar_evidence"] = calendar_obj
                    if has_malformed_prov:
                        entry["provenance_invalid"] = True
                    ca_log_for_marks = current.get("_corporate_action_log")
                    applied_for_marks = set(current.get("_applied_corporate_action_ids") or [])
                    if (
                        isinstance(ca_log_for_marks, dict)
                        and applied_for_marks
                        and not ref_symbol.startswith("ssf:")
                    ):
                        from services.execution.lean_runtime.paper_runtime import (
                            symbol_matches_corporate_action,
                        )

                        mark_day = str(ref_as_of_text or "")[:10]
                        for aid_m, ca_m in sorted(
                            ca_log_for_marks.items(),
                            key=lambda item: (
                                str((item[1].get("validated") or {}).get("effective_date") or ""),
                                item[0],
                            ),
                        ):
                            if aid_m in adjusted or aid_m not in applied_for_marks:
                                continue
                            v_ca = ca_m.get("validated") if isinstance(ca_m, dict) else None
                            if (
                                isinstance(v_ca, dict)
                                and mark_day
                                and mark_day < str(v_ca.get("effective_date") or "")
                                and symbol_matches_corporate_action(ref_symbol, v_ca)
                            ):
                                entry["price"] = float(entry["price"]) * float(v_ca["price_factor"])
                                adjusted[aid_m] = None
                    if adjusted:
                        entry["_adjusted_action_ids"] = list(adjusted)
                    marks[ref_symbol] = entry
                    changed = True
                    valid_ref_seen = True
                if changed or valid_ref_seen:
                    current["_marks_by_symbol"] = marks
                    failure = current.get("_valuation_failure")
                    failure_at = _parse_rfc3339(failure.get("at")) if isinstance(failure, dict) else None
                    if failure_at is not None and event_boundary_at is not None and event_boundary_at > failure_at:
                        current.pop("_valuation_failure", None)
                    if event_boundary_at is not None:
                        prior_attempt_at = _parse_rfc3339(current.get("_valuation_attempt_at"))
                        if prior_attempt_at is None or event_boundary_at > prior_attempt_at:
                            current["_valuation_attempt_at"] = event_boundary_at.isoformat().replace("+00:00", "Z")
                    rebuild_positions_needed = True

            # After the event's book and fills are applied, before rows are rebuilt from the labels.
            _bound_label_maps(current, _open_label_keys(current))
            book_changed = (
                _book_signature(current) != _book_signature(prior_summary)
                or (isinstance(current.get("ledger_book"), dict)
                    and existing_binding != binding_id)
            )
            unmarked = isinstance(current.get("ledger_book"), dict) and "positions_source" not in current
            if book_changed or unmarked or recovered_book is not None or current.get("_paper_account_recovery_error") or rebuild_positions_needed or (
                isinstance(current.get("_positions_by_symbol"), dict)
                and current.get("_positions_by_symbol")
            ):
                _rebuild_positions(current, book_superseded=self._book_superseded(current))
                if isinstance(prior_summary, dict):
                    if current.get("positions") == prior_summary.get("positions"):
                        current["positions"] = prior_summary["positions"]
                    if (
                        "positions_by_underlying" in current
                        and current.get("positions_by_underlying")
                        == prior_summary.get("positions_by_underlying")
                    ):
                        current["positions_by_underlying"] = prior_summary[
                            "positions_by_underlying"
                        ]

            _sync_ledger_cash_from_book(current)

            if book_changed:
                self._rebuild_superseded_books(summary_key, current)

            if bridge_repo is not None:
                current["engine_bridge_repo"] = bridge_repo
            if bridge_commit is not None:
                current["engine_bridge_commit"] = bridge_commit
            if bridge_path is not None:
                current["engine_bridge_path"] = bridge_path
            if runtime_adapter_version is not None:
                current["runtime_adapter_version"] = runtime_adapter_version

            # total_trades must never regress below the authoritative executed fill
            # counter, regardless of event ordering or stale metric payloads.
            executed = int(current.get("executed_trade_count") or 0)
            if executed:
                current["total_trades"] = max(int(current.get("total_trades") or 0), executed)

            _pool_risk_snapshot.apply_event(
                current, event, observation=observation,
                metadata=metadata if isinstance(metadata, dict) else {},
            )
            current["health_summary"] = self._health_summary(current)
            self._summaries[summary_key] = current
            self._persist_summary_change(summary_key, prior_summary, current)
            return _clone_json_value(current)

    def _binding_rollover_is_newer(
        self,
        current: dict[str, Any],
        event: dict[str, Any],
        *,
        candidate_binding_id: str,
        candidate_event_at: Optional[datetime],
        candidate_effective_at: Optional[datetime],
    ) -> tuple[bool, str]:
        """Decide whether a different binding may take ownership of a runtime.

        Binding IDs are immutable generations.  Once one has been replaced it
        is a tombstone for this runtime and can never reclaim the projection.
        For a previously unseen binding, require binding-generation evidence:
        comparable effective times, an effective time beyond a legacy
        projection's first-event boundary, or explicit replacement lineage.
        Event time alone proves when an event was created, not whether its
        binding generation is newer.
        """
        retired_binding_ids = {
            str(value)
            for value in current.get("_retired_binding_ids", [])
            if str(value).strip()
        }
        if candidate_binding_id in retired_binding_ids:
            return False, "retired_binding_reclaim"

        existing_binding = str(
            current.get("binding_id") or current.get("runtime_binding_id") or ""
        ).strip()
        rollback_parent = str(event.get("rollback_parent") or "").strip()
        if rollback_parent and rollback_parent == existing_binding and (
            candidate_event_at is not None or candidate_effective_at is not None
        ):
            return True, "explicit_replacement_lineage"

        _, current_effective_at = _strict_rfc3339(current.get("_binding_effective_at"))
        if current_effective_at is not None and candidate_effective_at is not None:
            if candidate_effective_at > current_effective_at:
                return True, "newer_binding_effective_at"
            return False, "binding_effective_at_not_newer"

        _, current_first_event_at = _strict_rfc3339(
            current.get("_binding_first_event_at")
            or current.get("last_event_at")
            or current.get("collected_at")
        )
        if candidate_effective_at is not None and current_effective_at is None:
            if current_first_event_at is None:
                return False, "binding_boundary_unavailable"
            if candidate_effective_at > current_first_event_at:
                return True, "binding_effective_at_after_legacy_boundary"
            return False, "binding_effective_at_not_after_legacy_boundary"

        if current_effective_at is not None:
            return False, "candidate_binding_effective_at_missing"
        if current_first_event_at is None or candidate_event_at is None:
            return False, "binding_boundary_unavailable"
        return False, "binding_effective_boundary_unavailable"

    @staticmethod
    def _set_binding_boundary(
        current: dict[str, Any],
        *,
        event_at_text: Optional[str],
        event_at: Optional[datetime],
        effective_at_text: Optional[str],
        effective_at: Optional[datetime],
        effective_source: Optional[str],
        reset: bool,
    ) -> None:
        if reset:
            current.pop("_binding_effective_at", None)
            current.pop("_binding_effective_source", None)
            current.pop("_binding_first_event_at", None)
            current.pop("_binding_latest_event_at", None)
            current.pop("_binding_boundary_at", None)
            current.pop("_binding_boundary_source", None)

        first_text, first_at = _strict_rfc3339(current.get("_binding_first_event_at"))
        latest_text, latest_at = _strict_rfc3339(current.get("_binding_latest_event_at"))
        if event_at is not None:
            if first_at is None or event_at < first_at:
                first_text, first_at = event_at_text, event_at
            if latest_at is None or event_at > latest_at:
                latest_text, latest_at = event_at_text, event_at
        if first_text is not None:
            current["_binding_first_event_at"] = first_text
        if latest_text is not None:
            current["_binding_latest_event_at"] = latest_text

        _, stored_effective_at = _strict_rfc3339(current.get("_binding_effective_at"))
        # A late same-binding event may upgrade a created_at-only legacy
        # projection with an effective boundary, but only if that boundary is
        # no later than the first event already attributed to the binding.
        if (
            stored_effective_at is None
            and effective_at is not None
            and (first_at is None or effective_at <= first_at)
        ):
            current["_binding_effective_at"] = effective_at_text
            current["_binding_effective_source"] = effective_source

        boundary_at = current.get("_binding_effective_at") or current.get(
            "_binding_first_event_at"
        )
        if boundary_at is not None:
            current["_binding_boundary_at"] = boundary_at
            current["_binding_boundary_source"] = (
                current.get("_binding_effective_source") or "event.created_at"
            )

    def _reject_binding_reclaim(
        self,
        summary_key: str,
        current: dict[str, Any],
        event: dict[str, Any],
        *,
        candidate_binding_id: str,
        reason: str,
        candidate_boundary_at: Optional[str],
    ) -> dict[str, Any]:
        diagnostics = (
            dict(current.get("projection_diagnostics"))
            if isinstance(current.get("projection_diagnostics"), dict)
            else {}
        )
        diagnostics["binding_rollover_rejection_count"] = int(
            diagnostics.get("binding_rollover_rejection_count") or 0
        ) + 1
        diagnostics["last_binding_rollover_rejection"] = {
            "reason": reason,
            "event_id": event.get("event_id"),
            "candidate_binding_id": candidate_binding_id or None,
            "current_binding_id": current.get("binding_id")
            or current.get("runtime_binding_id"),
            "candidate_boundary_at": candidate_boundary_at,
            "current_boundary_at": current.get("_binding_boundary_at")
            or current.get("_binding_latest_event_at")
            or current.get("last_event_at"),
            "recorded_at": utc_now_rfc3339(),
        }
        prior_summary = self._summaries.get(summary_key)
        current["projection_diagnostics"] = diagnostics
        self._summaries[summary_key] = current
        self._persist_summary_change(summary_key, prior_summary, current)
        return _clone_json_value(current)

    def backfill_missing_trade_episodes(
        self, trade_episode_store: Any, binding_events_reader: Any
    ) -> int:
        """Project canonical lifecycle events that never reached the episode store.

        Candidates are non-retired summaries whose ``ledger_fill_count`` exceeds
        the number of retained ``paper_fill_simulated`` events. Events come from
        ``binding_events_reader(binding_id, tenant_id=..., limit=100)``; those of
        the matching runtime with a journey id are replayed chronologically and,
        when ``trade_episode_id`` is absent, given a deterministic UUID5 per
        binding, position key and opening journey. Returns projected event count.
        """
        if (
            trade_episode_store is None
            or binding_events_reader is None
            or not hasattr(trade_episode_store, "retained_paper_fill_events")
            or not hasattr(trade_episode_store, "project_event")
        ):
            return 0
        with self._lock:
            candidates = [
                dict(current)
                for current in self._summaries.values()
                if isinstance(current, dict)
                and current.get("retired") is not True
                and str(current.get("state") or "") != "retired"
            ]
        projected = 0
        for current in candidates:
            identity = _summary_identity(current)
            if identity is None:
                continue
            tenant_id, runtime_id = identity
            binding_id = str(
                current.get("binding_id") or current.get("runtime_binding_id") or ""
            ).strip()
            lfc = current.get("ledger_fill_count")
            if (
                not binding_id
                or not isinstance(lfc, int)
                or isinstance(lfc, bool)
                or lfc <= 0
            ):
                continue
            retained = trade_episode_store.retained_paper_fill_events(
                tenant_id=tenant_id, runtime_id=runtime_id, binding_id=binding_id
            )
            if lfc <= len(retained):
                continue
            try:
                raw_events = binding_events_reader(
                    binding_id, tenant_id=tenant_id, limit=100
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("trade episode backfill read failed for %s: %s", binding_id, exc)
                continue
            projected += self._project_missing_episodes(
                trade_episode_store, raw_events or [], binding_id, runtime_id
            )
        return projected

    @staticmethod
    def _project_missing_episodes(
        trade_episode_store: Any,
        raw_events: list[Any],
        binding_id: str,
        runtime_id: str,
    ) -> int:
        def _journey(ev: dict[str, Any]) -> str:
            env = ev.get("correlation_envelope")
            return (
                _clean_text(ev.get("journey_id"))
                or (_clean_text(env.get("journey_id")) if isinstance(env, dict) else None)
                or ""
            )

        def _int(v: Any) -> int:
            return v if isinstance(v, int) and not isinstance(v, bool) else 0

        def _order(ev: dict[str, Any]) -> tuple[str, int, int]:
            return (
                str(ev.get("created_at") or ""),
                _int(ev.get("sequence_no")),
                _int(ev.get("ingested_seq")),
            )

        events = [
            ev
            for ev in raw_events
            if isinstance(ev, dict)
            and str(ev.get("runtime_id") or runtime_id) == runtime_id
            and ev.get("event_type") in _LIFECYCLE_IDENTITY_EVENT_TYPES
            and ev.get("event_id")
            and _journey(ev)
        ]
        events.sort(key=_order)
        journeys: dict[str, list[dict[str, Any]]] = {}
        for ev in events:
            journeys.setdefault(_journey(ev), []).append(ev)

        open_episode: dict[str, tuple[str, float]] = {}
        projected = 0
        for journey_id, j_events in journeys.items():
            fill = next(
                (e for e in j_events if e.get("event_type") == "paper_fill_simulated"),
                None,
            )
            if fill is None:
                continue
            meta = fill.get("metadata") if isinstance(fill.get("metadata"), dict) else {}
            metrics = fill.get("metrics") if isinstance(fill.get("metrics"), dict) else {}
            raw_sym = meta.get("symbol") or metrics.get("symbol")
            pos_key, _desc = _fill_instrument_descriptor(meta, raw_sym)
            if not isinstance(pos_key, str) or not pos_key.strip():
                continue
            post_qty = _finite_number(
                meta.get("position_quantity", metrics.get("position_quantity"))
            )
            existing_id = _clean_text(meta.get("trade_episode_id")) or _clean_text(
                fill.get("trade_episode_id")
            )
            prev = open_episode.get(pos_key)
            prev_id, prev_qty = prev if prev else (None, 0.0)
            new_id = existing_id or str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"pantheon:trade-episode:{binding_id}:{pos_key}:{journey_id}",
                )
            )
            reversal: Optional[dict[str, Any]] = None
            if post_qty is None:
                ep_id = existing_id or prev_id or new_id
            elif abs(post_qty) <= 1e-12:
                ep_id = existing_id or prev_id or new_id
                open_episode.pop(pos_key, None)
            elif prev_id is None or abs(prev_qty) <= 1e-12:
                ep_id = new_id
                open_episode[pos_key] = (ep_id, post_qty)
            elif (prev_qty > 0) == (post_qty > 0):
                ep_id = prev_id
                open_episode[pos_key] = (ep_id, post_qty)
            else:
                ep_id = new_id
                reversal = {
                    "closed_episode_id": prev_id,
                    "close_quantity": -prev_qty,
                    "opened_episode_id": new_id,
                    "open_quantity": post_qty,
                }
                open_episode[pos_key] = (ep_id, post_qty)
            for ev in j_events:
                ev_copy = json.loads(json.dumps(ev))
                ev_meta = ev_copy.get("metadata")
                if not isinstance(ev_meta, dict):
                    ev_meta = {}
                    ev_copy["metadata"] = ev_meta
                if not (
                    _clean_text(ev_copy.get("trade_episode_id"))
                    or _clean_text(ev_meta.get("trade_episode_id"))
                ):
                    ev_meta["trade_episode_id"] = ep_id
                if reversal and ev_copy.get("event_type") == "paper_fill_simulated":
                    ev_meta.setdefault("reversal", reversal)
                try:
                    if trade_episode_store.project_event(ev_copy) is not None:
                        projected += 1
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "trade episode backfill projection failed for %s: %s",
                        ev_copy.get("event_id"),
                        exc,
                    )
        return projected

    def backfill_open_position_costs(self, trade_episode_store: Any) -> int:
        """Rebuild missing cost, currency, and broker state once at startup.

        Candidate summaries are non-retired summaries with open positions in
        ``_positions_by_symbol`` and no prior cost state. Retained
        ``paper_fill_simulated`` events are read in-memory from
        ``trade_episode_store.retained_paper_fill_events`` for the exact
        ``(tenant_id, runtime_id, binding_id)`` identity.
        """
        if trade_episode_store is None or not hasattr(
            trade_episode_store, "retained_paper_fill_events"
        ):
            return 0

        updated_count = 0
        with self._lock:
            for summary_key, current in list(self._summaries.items()):
                if not isinstance(current, dict):
                    continue
                if current.get("retired") is True or str(current.get("state") or "") == "retired":
                    continue
                positions = current.get("_positions_by_symbol")
                if not isinstance(positions, dict) or not any(
                    isinstance(qty, (int, float))
                    and not isinstance(qty, bool)
                    and float(qty) != 0.0
                    for qty in positions.values()
                ):
                    continue
                legacy_future_costs = (
                    "_cost_by_symbol" in current
                    and "_cost_withheld" not in current
                    and "_cost_pending_fills" not in current
                    and _has_legacy_future_cost_entry(current)
                )
                if not legacy_future_costs and (
                    "_cost_by_symbol" in current
                    or "_cost_withheld" in current
                    or "_cost_applied_fill_count" in current
                    or "_cost_pending_fills" in current
                ):
                    continue

                identity = _summary_identity(current)
                if identity is None:
                    continue
                tenant_id, runtime_id = identity
                binding_id = str(
                    current.get("binding_id") or current.get("runtime_binding_id") or ""
                ).strip()
                if not binding_id:
                    continue

                retained_events = trade_episode_store.retained_paper_fill_events(
                    tenant_id=tenant_id,
                    runtime_id=runtime_id,
                    binding_id=binding_id,
                )

                currency_by_symbol: dict[str, str] = (
                    dict(current.get("_currency_by_symbol"))
                    if isinstance(current.get("_currency_by_symbol"), dict)
                    else {}
                )
                broker_by_symbol: dict[str, str] = (
                    dict(current.get("_broker_by_symbol"))
                    if isinstance(current.get("_broker_by_symbol"), dict)
                    else {}
                )

                instrument_by_key: dict[str, dict[str, Any]] = (
                    dict(current.get("_instrument_by_key"))
                    if isinstance(current.get("_instrument_by_key"), dict)
                    else {}
                )
                fills_by_lfc: dict[int, dict[str, Any]] = {}
                has_invalid_fill = False

                def _sort_key(ev: dict[str, Any]) -> tuple[int, str, str]:
                    meta = ev.get("metadata") if isinstance(ev.get("metadata"), dict) else {}
                    lfc = meta.get("ledger_fill_count")
                    lfc_key = (
                        lfc
                        if isinstance(lfc, int) and not isinstance(lfc, bool) and lfc >= 1
                        else 10**12
                    )
                    return (
                        lfc_key,
                        str(ev.get("created_at") or ""),
                        str(ev.get("event_id") or ""),
                    )

                for ev in sorted(retained_events, key=_sort_key):
                    meta = ev.get("metadata") if isinstance(ev.get("metadata"), dict) else {}
                    metrics = ev.get("metrics") if isinstance(ev.get("metrics"), dict) else {}
                    raw_sym = meta.get("symbol") or metrics.get("symbol")
                    sym, ev_descriptor = _fill_instrument_descriptor(meta, raw_sym)
                    usable_sym = isinstance(raw_sym, str) and bool(raw_sym.strip())
                    if usable_sym:
                        if ev_descriptor.get("instrument_id"):
                            instrument_by_key[sym] = dict(ev_descriptor)
                        raw_curr = meta.get("currency")
                        if isinstance(raw_curr, str) and raw_curr.strip():
                            currency_by_symbol[sym] = raw_curr.strip()
                        raw_broker = meta.get("broker")
                        if isinstance(raw_broker, str) and raw_broker.strip():
                            broker_by_symbol[sym] = raw_broker.strip()

                    raw_lfc = meta.get("ledger_fill_count")
                    if (
                        isinstance(raw_lfc, int)
                        and not isinstance(raw_lfc, bool)
                        and raw_lfc >= 1
                    ):
                        if raw_lfc not in fills_by_lfc:
                            fills_by_lfc[raw_lfc] = ev
                    else:
                        has_invalid_fill = True

                raw_expected = current.get("ledger_fill_count")
                expected_valid = (
                    isinstance(raw_expected, int)
                    and not isinstance(raw_expected, bool)
                    and raw_expected >= 1
                )
                found_fill_counts = sorted(fills_by_lfc.keys())
                cost_by_symbol: dict[str, dict[str, Any]] = {}
                replayed_positions: dict[str, float] = {}
                fold_ok = (
                    expected_valid
                    and not has_invalid_fill
                    and found_fill_counts == list(range(1, int(raw_expected) + 1))
                )
                if fold_ok:
                    for lfc in range(1, int(raw_expected) + 1):
                        ev = fills_by_lfc[lfc]
                        meta = ev.get("metadata") if isinstance(ev.get("metadata"), dict) else {}
                        metrics = ev.get("metrics") if isinstance(ev.get("metrics"), dict) else {}
                        raw_sym = meta.get("symbol") or metrics.get("symbol")
                        sym, ev_descriptor = _fill_instrument_descriptor(meta, raw_sym)
                        fill_mult = float(ev_descriptor.get("multiplier") or 1.0)
                        qty = metrics.get("fill_quantity")
                        price = metrics.get("fill_price")
                        if (
                            not isinstance(raw_sym, str)
                            or not raw_sym.strip()
                            or not isinstance(qty, (int, float))
                            or isinstance(qty, bool)
                            or not math.isfinite(float(qty))
                            or float(qty) == 0.0
                            or not isinstance(price, (int, float))
                            or isinstance(price, bool)
                            or not math.isfinite(float(price))
                            or float(price) <= 0.0
                        ):
                            fold_ok = False
                            break
                        replayed_positions[sym] = float(
                            replayed_positions.get(sym, 0.0)
                        ) + float(qty)
                        cost_by_symbol[sym] = _fold_symbol_cost(
                            cost_by_symbol.get(sym),
                            float(qty),
                            float(price),
                            fill_mult,
                            _fill_recognized_cost(
                                meta, kind=ev_descriptor.get("kind")
                            ),
                            ev_descriptor.get("kind"),
                        )

                if fold_ok:
                    all_symbols = set(positions.keys()) | set(replayed_positions.keys())
                    for sym in all_symbols:
                        raw_pos_qty = positions.get(sym, 0.0)
                        pos_qty = (
                            float(raw_pos_qty)
                            if isinstance(raw_pos_qty, (int, float))
                            and not isinstance(raw_pos_qty, bool)
                            else 0.0
                        )
                        rep_qty = float(replayed_positions.get(sym, 0.0))
                        if abs(pos_qty - rep_qty) > 1e-9:
                            fold_ok = False
                            break

                if currency_by_symbol:
                    current["_currency_by_symbol"] = currency_by_symbol
                if broker_by_symbol:
                    current["_broker_by_symbol"] = broker_by_symbol
                if instrument_by_key:
                    current["_instrument_by_key"] = instrument_by_key

                if fold_ok:
                    expected_int = int(raw_expected)
                    current["_cost_by_symbol"] = cost_by_symbol
                    current["_cost_applied_fill_count"] = expected_int
                    current["executed_trade_count"] = max(
                        int(current.get("executed_trade_count") or 0), expected_int
                    )
                elif legacy_future_costs:
                    # Authoritative history is unavailable: keep the persisted
                    # gross entries and leave their costs explicitly unknown.
                    log.warning(
                        "Legacy futures cost entries stay unknown for runtime_id=%s "
                        "binding_id=%s: retained fill history incomplete",
                        runtime_id,
                        binding_id,
                    )
                else:
                    _withhold_cost(current)
                    log.warning(
                        "Withholding runtime summary position cost during startup backfill "
                        "for runtime_id=%s binding_id=%s expected_fill_count=%s found_fill_counts=%s",
                        runtime_id,
                        binding_id,
                        raw_expected,
                        found_fill_counts,
                    )

                _rebuild_positions(current, book_superseded=self._book_superseded(current))
                _sync_ledger_cash_from_book(current)
                self._summaries[summary_key] = current
                updated_count += 1

            if updated_count > 0:
                self._persist()
        return updated_count

    def get(
        self,
        runtime_id: str,
        *,
        tenant_id: Optional[str] = None,
        now: Optional[datetime] = None,
        include_pool_equity_history: bool = False,
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            normalized_runtime_id = str(runtime_id).strip()
            if tenant_id is not None:
                key = json.dumps(
                    (str(tenant_id).strip(), normalized_runtime_id),
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                summary = self._summaries.get(key)
                return self._apply_staleness(
                    summary, now=now, include_pool_equity_history=include_pool_equity_history,
                ) if summary else None

            matches = [
                summary
                for summary in self._summaries.values()
                if str(summary.get("runtime_id") or "").strip() == normalized_runtime_id
            ]
            # Unscoped internal callers are retained for compatibility only
            # when the runtime identity is unambiguous.
            if len(matches) != 1:
                return None
            return self._apply_staleness(
                matches[0], now=now, include_pool_equity_history=include_pool_equity_history)

    def list(
        self,
        *,
        tenant_id: Optional[str] = None,
        now: Optional[datetime] = None,
        include_retired: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            return [
                self._apply_staleness(summary, now=now)
                for summary in sorted(
                    self._summaries.values(),
                    key=lambda item: (
                        str(item.get("tenant_id") or ""),
                        str(item.get("runtime_id") or ""),
                    ),
                )
                if (include_retired or summary.get("retired") is not True)
                and (
                    tenant_id is None
                    or str(summary.get("tenant_id") or "").strip()
                    == str(tenant_id).strip()
                )
            ]

    def _health_summary(self, summary: dict[str, Any]) -> dict[str, str]:
        has_bridge_identity = bool(summary.get("engine_bridge_repo") and summary.get("engine_bridge_commit"))
        connectivity_status = summary.get("connectivity_status")
        telemetry_state = "ok" if summary.get("last_heartbeat_at") else "degraded"
        if connectivity_status in {"degraded", "disconnected"}:
            telemetry_state = "degraded"
        broker_status = summary.get("broker_status")
        stage = str(summary.get("deployment_stage") or "paper").lower()
        stage_key = f"{stage}_runtime"
        if has_bridge_identity:
            bridge_status = "ok"
        elif (
            stage == "paper"
            and str(summary.get("environment") or "").lower() == "paper"
            and summary.get("runtime_package") == "paper_execution_runtime"
        ):
            bridge_status = "not_applicable"
        else:
            bridge_status = "degraded"
        return {
            stage_key: (
                "ok"
                if summary.get("state") == "active" and connectivity_status != "disconnected"
                else "degraded"
            ),
            "bridge": bridge_status,
            "telemetry": telemetry_state,
            "broker": broker_status if broker_status in {"ok", "degraded", "unavailable"} else "not_applicable",
        }

    def _book_superseded(self, current: dict[str, Any], *, exclude_key: Optional[str] = None) -> bool:
        """Another summary of this tenant stores a newer book of the same account."""
        book = current.get("ledger_book")
        if not isinstance(book, dict):
            return False
        for key, other in self._summaries.items():
            if (
                key != exclude_key
                and other.get("runtime_id") != current.get("runtime_id")
                and other.get("tenant_id") == current.get("tenant_id")
                and _book_supersedes(other.get("ledger_book"), book)
            ):
                return True
        return False

    def _rebuild_superseded_books(self, summary_key: str, current: dict[str, Any]) -> None:
        """Update predecessors when a publication supplies or withdraws lineage proof."""
        previous = self._summaries.get(summary_key, {}).get("ledger_book")
        newer = current.get("ledger_book")
        for key, other in list(self._summaries.items()):
            if key == summary_key or other.get("tenant_id") != current.get("tenant_id"):
                continue
            book = other.get("ledger_book")
            superseded = _book_supersedes(newer, book)
            if superseded == _book_supersedes(previous, book):
                continue
            # The old publication is still in the store until project_event commits.
            if not superseded and self._book_superseded(other, exclude_key=summary_key):
                continue
            rebuilt = dict(other)
            _rebuild_positions(rebuilt, book_superseded=superseded)
            _sync_ledger_cash_from_book(rebuilt)
            self._summaries[key] = rebuilt
            self._persist_summary_change(key, other, rebuilt)

    def _apply_staleness(
        self,
        summary: dict[str, Any],
        *,
        now: Optional[datetime] = None,
        include_pool_equity_history: bool = False,
    ) -> dict[str, Any]:
        projected = _clone_json_value(_pool_risk_snapshot.served_view(summary))
        if include_pool_equity_history:
            # From the unclipped retained rows, never from the served 20.
            history = _pool_risk_snapshot.equity_history(summary)
            if history is not None:
                projected["pool_equity_history"] = history
        if (
            now is not None
            and (
                (isinstance(projected.get("_positions_by_symbol"), dict)
                 and projected.get("_positions_by_symbol"))
                or isinstance(projected.get("ledger_book"), dict)
            )
        ):
            _rebuild_positions(
                projected, reference_at=now.astimezone(timezone.utc),
                book_superseded=self._book_superseded(projected),
            )
            _sync_ledger_cash_from_book(projected)
        heartbeat_at = _parse_rfc3339(projected.get("last_heartbeat_at"))
        if heartbeat_at is None or projected.get("retired") is True:
            return projected

        reference = now or datetime.now(timezone.utc)
        age_seconds = (reference - heartbeat_at).total_seconds()
        if age_seconds > self._heartbeat_stale_after_seconds:
            projected["state"] = "degraded"
            if projected.get("connectivity_status") != "disconnected":
                projected["connectivity_status"] = "degraded"
            health = dict(projected.get("health_summary") or {})
            health["telemetry"] = "degraded"
            stage = str(projected.get("deployment_stage") or "paper").lower()
            stage_key = f"{stage}_runtime"
            health[stage_key] = "degraded"
            projected["health_summary"] = health
            projected["staleness"] = {
                "last_known_at": projected.get("last_heartbeat_at"),
                "age_seconds": int(age_seconds),
                "threshold_seconds": self._heartbeat_stale_after_seconds,
            }
        return projected

    def _normalize_loaded_summary(self, item: dict[str, Any]) -> None:
        recent_lifecycle_event_ids = _append_recent_lifecycle_event_id(
            item.get("recent_lifecycle_event_ids"),
            None,
            limit=self._recent_lifecycle_event_limit,
        )
        if recent_lifecycle_event_ids:
            item["recent_lifecycle_event_ids"] = recent_lifecycle_event_ids
        else:
            item.pop("recent_lifecycle_event_ids", None)

    def _cleanup_stale_tmp_files(self) -> None:
        if self._path is None:
            return
        parent = self._path.parent
        if not parent.exists():
            return
        prefix = f"{self._path.name}."
        for candidate in parent.glob(f"{self._path.name}.*.tmp"):
            if candidate.name.startswith(prefix) and candidate.name.endswith(".tmp"):
                try:
                    candidate.unlink()
                except OSError:
                    pass

    def _replay_delta_journal(self, normalized: dict[str, dict[str, Any]]) -> int:
        if self._delta_path is None or not self._delta_path.exists():
            return 0
        try:
            raw_text = self._delta_path.read_text(encoding="utf-8")
        except OSError:
            return 0
        replayed = 0
        for raw_line in raw_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            op = record.get("op")
            raw_key = record.get("key")
            if op == "set":
                summary = record.get("summary")
                if not isinstance(summary, dict):
                    continue
                item = dict(summary)
                key = str(raw_key).strip() if isinstance(raw_key, str) and raw_key.strip() else _summary_key(item)
                if not key:
                    continue
                self._normalize_loaded_summary(item)
                normalized[key] = item
                replayed += 1
            elif op == "patch":
                if not isinstance(raw_key, str) or not raw_key.strip():
                    continue
                key = raw_key.strip()
                target = dict(normalized.get(key, {}))
                unset_fields = record.get("unset")
                if isinstance(unset_fields, list):
                    for field in unset_fields:
                        if isinstance(field, str):
                            target.pop(field, None)
                set_fields = record.get("set")
                if isinstance(set_fields, dict):
                    target.update(set_fields)
                resolved_key = _summary_key(target) or key
                self._normalize_loaded_summary(target)
                normalized[resolved_key] = target
                replayed += 1
        return replayed

    def _load(self) -> None:
        if self._path is None:
            return
        self._cleanup_stale_tmp_files()
        path_exists = self._path.exists()
        delta_exists = self._delta_path is not None and self._delta_path.exists()
        if not path_exists and not delta_exists:
            return
        normalized: dict[str, dict[str, Any]] = {}
        if path_exists:
            try:
                payload = json.loads(self._path.read_text(encoding="utf-8").strip() or "{}")
            except (OSError, json.JSONDecodeError):
                if not delta_exists:
                    return
                payload = None
            if payload is not None:
                if isinstance(payload, dict) and isinstance(payload.get("summaries"), dict):
                    payload = payload["summaries"]
                if isinstance(payload, dict):
                    records = payload.values()
                elif isinstance(payload, list):
                    records = payload
                else:
                    records = []
                for item in records:
                    if not isinstance(item, dict):
                        continue
                    key = _summary_key(item)
                    if key:
                        self._normalize_loaded_summary(item)
                        normalized[key] = item
        replayed_deltas = 0
        if delta_exists:
            replayed_deltas = self._replay_delta_journal(normalized)
        self._summaries = normalized
        self._load_normalized_cash_keys.clear()
        for key, item in self._summaries.items():
            source = item.get("positions_source")
            if source == "ledger_book":
                if self._book_superseded(item):
                    continue
                book = _book_view(item)
                if book is None or book["unavailable"]:
                    continue
            elif not (source == "ledger_book_unavailable" and isinstance(item.get(_BINDING_SWITCH_KEY), dict)):
                continue
            before = tuple((k in item, type(item.get(k)), item.get(k)) for k in _LEDGER_CASH_KEYS)
            _sync_ledger_cash_from_book(item)
            if replayed_deltas == 0 and tuple(
                (k in item, type(item.get(k)), item.get(k)) for k in _LEDGER_CASH_KEYS
            ) != before:
                self._load_normalized_cash_keys.add(key)
        if replayed_deltas > 0:
            self._persist()
        elif delta_exists and self._delta_path is not None:
            self._close_delta_fd()
            try:
                self._delta_path.unlink()
            except OSError:
                pass
        if self._path.exists():
            self._last_full_persist_at = time.monotonic()

    def _close_delta_fd(self) -> None:
        if self._delta_fd is not None:
            try:
                os.close(self._delta_fd)
            except OSError:
                pass
            self._delta_fd = None

    def _append_delta_record(self, record: dict[str, Any]) -> None:
        if self._delta_path is None:
            return
        encoded = (
            json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n"
        ).encode("utf-8")
        if self._delta_fd is None or not self._delta_path.exists():
            self._close_delta_fd()
            self._delta_path.parent.mkdir(parents=True, exist_ok=True)
            self._delta_fd = os.open(
                self._delta_path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o644,
            )
        view = memoryview(encoded)
        while view:
            written = os.write(self._delta_fd, view)
            view = view[written:]
        os.fsync(self._delta_fd)
        self._dirty_since_full_persist = True
        self._delta_persist_count += 1

    def _persist_summary_change(
        self,
        summary_key: str,
        prior_summary: Optional[dict[str, Any]],
        current: dict[str, Any],
    ) -> None:
        if self._path is None:
            return
        with self._lock:
            now = time.monotonic()
            if not self._path.exists():
                self._persist()
                return
            if (
                self._last_full_persist_at is not None
                and (now - self._last_full_persist_at) >= self._FULL_PERSIST_INTERVAL_SECONDS
            ):
                self._persist()
                return
            if self._last_full_persist_at is None:
                self._last_full_persist_at = now
            if prior_summary is None:
                self._load_normalized_cash_keys.discard(summary_key)
                record: dict[str, Any] = {
                    "op": "set",
                    "key": summary_key,
                    "summary": current,
                }
            else:
                changed_fields = {
                    k: v
                    for k, v in current.items()
                    if k not in prior_summary or not _json_value_equal(prior_summary[k], v)
                }
                removed_fields = [k for k in prior_summary if k not in current]
                if summary_key in self._load_normalized_cash_keys:
                    for cash_key in _LEDGER_CASH_KEYS:
                        if cash_key in current:
                            changed_fields[cash_key] = current[cash_key]
                        elif cash_key not in removed_fields:
                            removed_fields.append(cash_key)
                    self._load_normalized_cash_keys.discard(summary_key)
                record = {
                    "op": "patch",
                    "key": summary_key,
                    "set": changed_fields,
                }
                if removed_fields:
                    record["unset"] = removed_fields
            self._append_delta_record(record)

    def flush(self) -> None:
        """Fold any pending delta records into the main summary file."""
        if self._path is None:
            return
        with self._lock:
            delta_exists = self._delta_path is not None and self._delta_path.exists()
            if self._dirty_since_full_persist or delta_exists:
                self._persist()

    def close(self) -> None:
        """Flush pending summary updates on graceful stop."""
        self.flush()
        self._close_delta_fd()

    def _persist(self) -> None:
        if self._path is None:
            return
        with self._lock:
            self._close_delta_fd()
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._cleanup_stale_tmp_files()
            tmp_path = self._path.with_name(f"{self._path.name}.{uuid.uuid4().hex}.tmp")
            payload = json.dumps(self._summaries, indent=2, sort_keys=True)
            with tmp_path.open("w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self._path)
            if self._delta_path is not None:
                try:
                    self._delta_path.unlink()
                except FileNotFoundError:
                    pass
            self._dirty_since_full_persist = False
            self._load_normalized_cash_keys.clear()
            self._last_full_persist_at = time.monotonic()
            self._full_persist_count += 1
