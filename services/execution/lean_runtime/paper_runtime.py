"""Truthful paper execution runtime package for the VM-2 execution plane."""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import math
import os
import re
import threading
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

try:  # Taiwan symbol normalization lives at the shioaji adapter boundary
    from ..shioaji_adapter import normalize_taiwan_symbol
except Exception:  # pragma: no cover - fallback if package path differs at runtime
    def normalize_taiwan_symbol(symbol, venue=None):  # type: ignore[misc]
        s = str(symbol).strip().upper()
        ticker = s.rsplit(".", 1)[0] if "." in s else s
        suffix = s.rsplit(".", 1)[1] if "." in s else "TW"
        return ticker, {"TPEX": "OTC", "TWO": "OTC"}.get(suffix, "TSE")
from dataclasses import dataclass, field, replace as _dc_replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import parse_qs, urlparse, quote, urlencode

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_RUNTIME_MANAGER_DIR = Path(__file__).resolve().parents[2] / "runtime-manager"
if str(_RUNTIME_MANAGER_DIR) not in sys.path:
    sys.path.insert(0, str(_RUNTIME_MANAGER_DIR))

from runtime_manager_client import RuntimeManagerClient
from services.foundation.reliable_delivery import (
    atomic_write_text,
    sweep_stale_temp_siblings,
)
from services.execution.lean_runtime.taiwan_cash_costs import (
    buy_cash_required,
    cash_share_costs,
)
from services.execution.lean_runtime.pending_signal_store import (
    BINDING_QUEUE_KEY_PREFIX,
    PendingSignalStore,
    binding_queue_key,
    build_pending_signal_store,
)
from services.execution.lean_runtime.performance_telemetry import (
    MarketMark,
    RollingDrawdownTracker,
    SourceIngestMarkProvider,
    value_portfolio,
)
from services.execution.lean_runtime.futures_session_inputs import (
    DatasetFuturesMarkProvider,
)
from services.execution.lean_runtime.bootstrap_contract import ALLOWED_ENGINE_BRIDGE_REMOTES, ALLOWED_ENGINE_BRIDGE_SOURCE_PATHS
from services.execution.lean_runtime.instrument_candidates import (
    _optional_date,
    _sector_limit_for_key,
    governed_twse_holidays,
    is_trading_day,
    last_trading_day,
    lookup_final_settlement_price,
    normalize_underlying_code,
    parse_instrument_id,
    previous_trading_day,
    read_avg_daily_volume,
    read_industry_classifications,
)
from services.execution.lean_runtime.runtime_context import PantheonRuntimeContext, RuntimeContextError
from services.execution.lean_runtime.runtime_identity import RuntimeIdentity
from services.execution.lean_runtime.signal_consumer import SignalConsumer
from services.execution.lean_runtime.taifex_fee_schedule import (
    compute_open_or_close_cost,
    compute_settlement_cost,
)
from services.broker.paper_simulation import simulate_paper_order
from services.capital.risk_policy import (
    RiskPolicy,
    RiskPolicyDecision,
    RiskPolicyError,
    RiskPolicyEvaluationContext,
    RiskPolicyEvaluator,
    RiskPolicyLoadError,
    RiskPolicyTargetType,
    LADDER_HALVED,
    LADDER_HALVED_BUDGET_FACTOR,
    LADDER_NORMAL,
    LADDER_REDUCE_ONLY,
    LADDER_STATES,
    drawdown_ladder_policy_key,
    drawdown_ladder_step,
    drawdown_ladder_thresholds,
    load_risk_policy,
    load_risk_policy_model,
    normalize_risk_policy,
    read_capital_pool_record,
    resolve_bound_pool_risk_policy,
    risk_policy_digest,
)
from services.trade_journey.correlation_envelope import (
    CorrelationEnvelopeError,
    propagate_envelope,
    validate_envelope,
)

log = logging.getLogger(__name__)


def paper_account_identity(binding: Mapping[str, Any]) -> dict[str, str]:
    """The paper book belongs to a tenant/runtime/pool, never a publication."""
    metadata = binding.get("metadata") or {}
    if not isinstance(metadata, Mapping):
        raise ValueError("paper_account_binding_metadata_invalid")
    identity = {
        field: str(binding.get(field) or metadata.get(field) or "").strip()
        for field in ("tenant_id", "runtime_id", "capital_pool_id", "deployment_mode")
    }
    if any(binding.get(key) and metadata.get(key) and binding[key] != metadata[key]
           for key in identity):
        raise ValueError('paper_account_conflicting_identity')
    # Runtime-manager's default tenant is explicit in the worker environment.
    identity["tenant_id"] = identity["tenant_id"] or os.getenv("PANTHEON_TENANT_ID", "default")
    if not all(identity.values()) or identity["deployment_mode"] != "paper":
        raise ValueError("paper_account_identity_invalid")
    return identity


def paper_account_state_filename(binding: Mapping[str, Any]) -> str:
    identity = paper_account_identity(binding)
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return f"paper-account-{digest}.json"


def verified_paper_account_lineage(
    binding: Mapping[str, Any], bindings: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Verify unique child-to-parent forward edges in the authoritative catalog.

    RuntimeBindingStore.cutover persists the child's forward metadata and the
    parent's retirement atomically; it does not persist an inverse pointer.
    Matching a pool or runtime alone does not confer permission to adopt a book.
    A truncated catalog, rollback, cycle, or disconnected account fails closed.
    """
    identity = paper_account_identity(binding)
    by_id = {}
    for item in bindings:
        bid = item.get('binding_id')
        if not isinstance(bid, str) or not bid or bid in by_id:
            raise ValueError('paper_account_binding_catalog_duplicate_or_invalid')
        by_id[bid] = dict(item)
    current = by_id.get(str(binding.get("binding_id") or ""))
    if current is None or paper_account_identity(current) != identity:
        raise ValueError("paper_account_binding_catalog_missing")
    children: dict[str, list[str]] = {}
    for item in by_id.values():
        metadata = item.get('metadata') or {}
        if isinstance(metadata, Mapping) and metadata.get('replacement_parent_binding_id'):
            parent_id = str(metadata['replacement_parent_binding_id'])
            children.setdefault(parent_id, []).append(item['binding_id'])
    lineage: list[dict[str, Any]] = []
    seen: set[str] = set()
    while current is not None:
        bid = current["binding_id"]
        if bid in seen or len(seen) >= 4096:
            raise ValueError("paper_account_lineage_cycle_or_limit")
        seen.add(bid)
        if paper_account_identity(current) != identity:
            raise ValueError("paper_account_lineage_identity_mismatch")
        lineage.append(current)
        metadata = current.get("metadata") or {}
        if current.get('rollback_parent') or current.get('rollback_action_type'):
            raise ValueError('paper_account_forward_lineage_unverified')
        parent_id = metadata.get("replacement_parent_binding_id")
        if not parent_id:
            if metadata.get('replacement_kind'):
                raise ValueError('paper_account_forward_lineage_unverified')
            break
        parent = by_id.get(str(parent_id))
        if (metadata.get("replacement_kind") != "forward" or parent is None
                or parent.get("status") != "retired"
                or children.get(str(parent_id)) != [bid]
                or (parent.get("replacement_binding_id")
                    and parent["replacement_binding_id"] != bid)):
            raise ValueError("paper_account_forward_lineage_unverified")
        old_persona = parent.get("persona_id") or (parent.get("metadata") or {}).get("persona_id")
        new_persona = current.get("persona_id") or metadata.get("persona_id")
        if old_persona != new_persona:
            raise ValueError("paper_account_lineage_persona_mismatch")
        current = parent
    for item in by_id.values():
        try:
            same_account = paper_account_identity(item) == identity
        except ValueError:
            continue
        if same_account and item["binding_id"] not in seen:
            raise ValueError("paper_account_disconnected_binding")
    return list(reversed(lineage))


_HALT_BINDING_STATUSES = frozenset({"paused", "pending_pause", "failed", "retired"})
CORPORATE_ACTION_ADJUSTED_EVENT_TYPE = "paper_corporate_action_adjusted"
ADJUSTABLE_CORPORATE_ACTION_KINDS = frozenset(
    {
        "split",
        "reverse_split",
        "par_value_change",
        "capital_reduction",
        "stock_dividend",
    }
)
DEFAULT_CORPORATE_ACTION_STORE_ROOT = "/data/source-ingest/market_data_store"
_TW_CORP_ACTION_CODE_RE = re.compile(r"^[0-9][0-9A-Za-z]{3,5}$")
_TW_CORP_ACTION_SUFFIX_VENUE = {
    "TW": "TWSE",
    "TSE": "TWSE",
    "TWSE": "TWSE",
    "TWO": "TPEx",
    "OTC": "TPEx",
    "TPEX": "TPEx",
}


def resolve_corporate_action_store_root(
    root: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    if root is not None and str(root).strip():
        return Path(str(root).strip())
    source = os.environ if env is None else env
    for key in (
        "PANTHEON_CORPORATE_ACTION_STORE_ROOT",
        "GOVERNED_MARKET_STORE_ROOT",
        "PANTHEON_TAIFEX_SSF_NORMALIZED_ROOT",
    ):
        value = str(source.get(key) or "").strip()
        if value:
            return Path(value)
    return Path(DEFAULT_CORPORATE_ACTION_STORE_ROOT)


def taiwan_corporate_action_symbol(symbol: Any) -> str | None:
    """Map an execution/book symbol to a governed ``tw_corporate_action`` code."""
    raw = str(symbol or "").strip()
    if not raw or raw.startswith("ssf:"):
        return None
    if raw.startswith("eq:"):
        raw = raw[3:].strip()
    if "." in raw:
        code, suffix = raw.rsplit(".", 1)
        code = code.strip().upper()
        venue = _TW_CORP_ACTION_SUFFIX_VENUE.get(suffix.strip().upper())
        if not venue or not _TW_CORP_ACTION_CODE_RE.fullmatch(code):
            return None
        return f"{code}.{venue}"
    code = raw.upper()
    if _TW_CORP_ACTION_CODE_RE.fullmatch(code):
        return code
    return None


_APPLIED_CORPORATE_ACTION_UNITS_CAP = 64
LEDGER_BOOK_ROW_LIMIT = 200
LEDGER_BOOK_LINEAGE_LIMIT = 1000
LEDGER_TURNOVER_SESSION_KEEP = 30
_LEDGER_BOOK_OPEN_STATUSES = ("open", "settlement_pending")
_LEDGER_BOOK_ROW_KEYS = (
    "instrument_id", "symbol", "normalised_underlying", "kind", "contract", "contract_month",
    "multiplier", "quantity", "average_entry_price", "costs", "realized_pnl", "status",
    "opened_session", "last_fill_session",
)
_PAPER_ACCOUNT_CODE_RE = re.compile(r"(?:^|: )(paper_account_[a-z0-9_]+)$")


def ledger_book_from_state(state: Mapping[str, Any]) -> dict[str, Any]:
    """The published book, derived only from saved-ledger fields (no marks, no margin).

    One function for the runtime and for readers of the ledger file, so both
    sides see the same rows. ``ledger_revision`` is added by the caller.
    """
    rows = []
    for pos in state.get("instrument_positions") or []:
        if not isinstance(pos, Mapping) or pos.get("status") not in _LEDGER_BOOK_OPEN_STATUSES:
            continue
        rows.append({key: pos.get(key) for key in _LEDGER_BOOK_ROW_KEYS})
    rows.sort(key=lambda r: (str(r["normalised_underlying"]), str(r["instrument_id"])))
    unavailable_reason = None
    if len(rows) > LEDGER_BOOK_ROW_LIMIT:
        rows, unavailable_reason = None, "paper_account_position_row_limit"
    lineage = state.get("binding_lineage")
    if not isinstance(lineage, list) or not lineage or len(lineage) > LEDGER_BOOK_LINEAGE_LIMIT:
        lineage = None
    turnover = state.get("turnover_by_session")
    return {
        "initial_cash": state.get("initial_cash"),
        "cash": state.get("cash"),
        "fill_count": state.get("fill_count"),
        "realized_pnl": state.get("realized_pnl"),
        "total_costs": state.get("total_costs"),
        "positions": rows,
        "binding_lineage": list(lineage) if lineage is not None else None,
        "turnover_by_session": dict(turnover) if isinstance(turnover, Mapping) else None,
        "unavailable_reason": unavailable_reason,
    }


def symbol_matches_corporate_action(symbol: Any, action: Mapping[str, Any]) -> bool:
    """Whether ``symbol`` (e.g. ``0050.TW`` or ``0050``) matches an official action row."""
    mapped = taiwan_corporate_action_symbol(symbol)
    if not mapped:
        return False
    action_symbol = str(action.get("symbol") or "").strip().upper()
    action_venue = str(action.get("venue") or "").strip()
    if not action_symbol:
        return False
    if "." in mapped:
        sym_code, sym_venue = mapped.split(".", 1)
        if sym_code != action_symbol:
            return False
        if action_venue and sym_venue != action_venue:
            return False
        return True
    return mapped == action_symbol


_PAR_ARROW_RATIO_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:->|→)\s*(\d+(?:\.\d+)?)\s*$")
_PER_THOUSAND_SHARES_RE = re.compile(r"^\s*([0-9,]+(?:\.\d+)?)\s*(?:股)?\s*$")
_PLAIN_DECIMAL_RE = re.compile(r"^\s*([0-9,]+(?:\.\d+)?)\s*$")


def _taiwan_reference_tick(reference_price: float, *, symbol: str = "") -> float:
    """Official Taiwan exchange price tick size used to confirm reference prices."""
    clean_sym = str(symbol or "").strip().upper()
    if clean_sym.startswith("00"):
        return 0.01 if reference_price < 50.0 else 0.05
    if reference_price < 10.0:
        return 0.01
    if reference_price < 50.0:
        return 0.05
    if reference_price < 100.0:
        return 0.10
    if reference_price < 500.0:
        return 0.50
    if reference_price < 1000.0:
        return 1.0
    return 5.0


def _resolve_corporate_action_quantity_ratio(
    action: Mapping[str, Any],
    *,
    action_type: str,
    symbol: str,
    qf: float,
    pf: float,
    ref_price: float,
) -> tuple[Fraction | None, str | None]:
    """Derive the exact rational ``quantity_factor`` with supporting evidence.

    Reverse-split factors published by TWSE/TPEx can be truncated/rounded
    decimals of exact unit ratios (e.g. ``00632R`` ``0.14285714`` for ``1/7``,
    ``00676R`` ``0.16666667`` for ``1/6``). When a published decimal matches a
    small rational ratio to within its publication ULP AND the official
    reference price / price factor confirms it within one exchange tick, return
    that exact ``Fraction`` so share counts like ``7000 * (1/7)`` stay exact
    ``1000`` instead of flooring ``999.99998`` to ``999``.
    """
    raw_num = action.get("quantity_factor_numerator")
    raw_den = action.get("quantity_factor_denominator")
    if raw_num is not None or raw_den is not None:
        if (
            isinstance(raw_num, bool)
            or isinstance(raw_den, bool)
            or not isinstance(raw_num, int)
            or not isinstance(raw_den, int)
            or raw_num <= 0
            or raw_den <= 0
        ):
            return None, "corporate_action_invalid_quantity_ratio"
        cand = Fraction(raw_num, raw_den)
        if abs(float(cand) - qf) > max(1e-6, 1e-6 * float(cand)):
            return None, "corporate_action_conflicting_quantity_ratio"
        return cand, None

    ratio_text = str(action.get("ratio_as_published") or "").strip()

    if action_type == "par_value_change":
        old_par = action.get("old_par_value")
        new_par = action.get("new_par_value")
        if (
            not isinstance(old_par, bool)
            and not isinstance(new_par, bool)
            and isinstance(old_par, (int, float))
            and isinstance(new_par, (int, float))
            and math.isfinite(float(old_par))
            and math.isfinite(float(new_par))
            and float(old_par) > 0.0
            and float(new_par) > 0.0
        ):
            cand = Fraction(Decimal(str(old_par))) / Fraction(Decimal(str(new_par)))
            if abs(float(cand) - qf) <= max(1e-6, 1e-6 * float(cand)):
                return cand, None
        arrow_m = _PAR_ARROW_RATIO_RE.match(ratio_text)
        if arrow_m:
            old_d, new_d = Decimal(arrow_m.group(1)), Decimal(arrow_m.group(2))
            if old_d > 0 and new_d > 0:
                cand = Fraction(old_d) / Fraction(new_d)
                if abs(float(cand) - qf) <= max(1e-6, 1e-6 * float(cand)):
                    return cand, None

    if action_type in {"capital_reduction", "stock_dividend"} and ratio_text:
        shares_m = _PER_THOUSAND_SHARES_RE.match(ratio_text)
        if shares_m:
            try:
                shares_dec = Decimal(shares_m.group(1).replace(",", ""))
            except InvalidOperation:
                shares_dec = None
            if shares_dec is not None and shares_dec >= 0:
                cand = (
                    (Fraction(shares_dec) / 1000)
                    if action_type == "capital_reduction"
                    else (1 + Fraction(shares_dec) / 1000)
                )
                if cand > 0 and abs(float(cand) - qf) <= 1e-12:
                    return cand, None

    dec: Decimal | None = None
    if ratio_text:
        plain_m = _PLAIN_DECIMAL_RE.match(ratio_text)
        if plain_m:
            try:
                d_cand = Decimal(plain_m.group(1).replace(",", ""))
                if d_cand > 0 and abs(float(d_cand) - qf) <= 1e-12:
                    dec = d_cand
            except InvalidOperation:
                dec = None
    if dec is None:
        dec = Decimal(str(qf))

    raw_frac = Fraction(dec)
    scale = max(0, -dec.as_tuple().exponent)
    if action_type in {"reverse_split", "split", "par_value_change"} and scale >= 4:
        cand = raw_frac.limit_denominator(200)
        if cand > 0 and cand != raw_frac:
            pow10 = 10**scale
            published_int = int(raw_frac * pow10)
            scaled_cand = cand * pow10
            trunc_match = (scaled_cand.numerator // scaled_cand.denominator) == published_int
            round_match = abs(cand - raw_frac) <= Fraction(1, 2 * pow10)
            if trunc_match or round_match:
                raw_cd = action.get("cash_dividend")
                cash_div = (
                    float(raw_cd)
                    if not isinstance(raw_cd, bool)
                    and isinstance(raw_cd, (int, float))
                    and math.isfinite(float(raw_cd))
                    and float(raw_cd) > 0.0
                    else 0.0
                )
                raw_prev = action.get("previous_close")
                prev_close = (
                    float(raw_prev)
                    if not isinstance(raw_prev, bool)
                    and isinstance(raw_prev, (int, float))
                    and math.isfinite(float(raw_prev))
                    and float(raw_prev) > 0.0
                    else None
                )
                tick = _taiwan_reference_tick(ref_price, symbol=symbol)
                if prev_close is not None:
                    expected_ref = (prev_close - cash_div) / float(cand)
                else:
                    implied_prev = (
                        ref_price + (cash_div / float(cand) if cash_div else 0.0)
                    ) / pf
                    expected_ref = (implied_prev - cash_div) / float(cand)
                if abs(ref_price - expected_ref) <= tick + 1e-9:
                    return cand, None

    return raw_frac, None


def validate_corporate_action_row(
    action: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate an official ``tw_corporate_action`` row fail-closed.

    ``tw_corporate_action`` (SOURCE-TW-CORPORATE-ACTION-REFERENCE-PRICES-20261202)
    publishes ``quantity_factor = new_shares / old_shares`` (e.g. 4.0 for a
    1-for-4 split, 0.25 for a 4-for-1 reverse split) and
    ``price_factor = (reference_price + cash_dividend / quantity_factor) / previous_close``
    (e.g. ~0.25 for a 1-for-4 split, 4.0 for a 4-for-1 reverse split), matching
    ``services/source_ingestion/price_adjustment.py``.
    """
    if not isinstance(action, Mapping):
        return None, "corporate_action_invalid_identity"
    action_type = str(action.get("action_type") or "").strip()
    if action_type == "cash_dividend":
        return None, "cash_dividend_not_adjusted"
    if action_type not in ADJUSTABLE_CORPORATE_ACTION_KINDS:
        return None, "corporate_action_unsupported_kind"
    if action.get("adjustment_eligible") is False:
        return None, "corporate_action_not_adjustment_eligible"
    action_id_val = str(action.get("action_id") or "").strip()
    symbol = str(action.get("symbol") or "").strip().upper()
    effective_date = str(action.get("effective_date") or "").strip()
    venue = str(action.get("venue") or "").strip()
    if not action_id_val or not symbol or not effective_date:
        return None, "corporate_action_invalid_identity"
    try:
        if date.fromisoformat(effective_date).isoformat() != effective_date:
            return None, "corporate_action_invalid_identity"
    except ValueError:
        return None, "corporate_action_invalid_identity"

    def _pos_num(raw: Any) -> float | None:
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        val = float(raw)
        return val if math.isfinite(val) and val > 0.0 else None

    qf = _pos_num(action.get("quantity_factor"))
    if qf is None:
        return None, "corporate_action_missing_quantity_factor"
    pf = _pos_num(action.get("price_factor"))
    if pf is None:
        return None, "corporate_action_missing_price_factor"
    ref_price = _pos_num(action.get("reference_price"))
    if ref_price is None:
        return None, "corporate_action_missing_reference_price"

    exact_ratio, ratio_err = _resolve_corporate_action_quantity_ratio(
        action,
        action_type=action_type,
        symbol=symbol,
        qf=qf,
        pf=pf,
        ref_price=ref_price,
    )
    if exact_ratio is None:
        return None, ratio_err or "corporate_action_invalid_quantity_ratio"

    capital_return = 0.0
    if action_type == "capital_reduction":
        raw_ret = action.get("capital_return")
        if isinstance(raw_ret, bool) or not isinstance(raw_ret, (int, float)):
            return None, "corporate_action_missing_capital_return"
        ret_val = float(raw_ret)
        if not math.isfinite(ret_val) or ret_val < 0.0:
            return None, "corporate_action_missing_capital_return"
        raw_fields = action.get("raw_fields")
        if (
            isinstance(raw_fields, Mapping)
            and str(raw_fields.get("減資原因") or "").strip() == "退還股款"
            and ret_val <= 0.0
        ):
            return None, "corporate_action_missing_capital_return"
        capital_return = ret_val

    return {
        "action_id": action_id_val,
        "venue": venue,
        "symbol": symbol,
        "action_type": action_type,
        "effective_date": effective_date,
        "quantity_factor": float(exact_ratio),
        "quantity_factor_numerator": int(exact_ratio.numerator),
        "quantity_factor_denominator": int(exact_ratio.denominator),
        "price_factor": pf,
        "reference_price": ref_price,
        "capital_return": capital_return,
        "halt_start": action.get("halt_start"),
        "resume_date": action.get("resume_date"),
    }, None


def compute_corporate_action_quantity(
    quantity: float,
    quantity_factor: float | Fraction,
    *,
    numerator: int | None = None,
    denominator: int | None = None,
) -> tuple[float, float, float]:
    """Return ``(exact_qty, whole_qty, fractional_remainder)`` rounding down to whole shares."""
    if numerator is not None and denominator is not None:
        ratio = Fraction(int(numerator), int(denominator))
    elif isinstance(quantity_factor, Fraction):
        ratio = quantity_factor
    else:
        ratio = Fraction(Decimal(str(float(quantity_factor))))
    q_frac = Fraction(Decimal(str(float(quantity))))
    exact_frac = q_frac * ratio
    if exact_frac >= 0:
        whole_int = exact_frac.numerator // exact_frac.denominator
    else:
        abs_frac = -exact_frac
        whole_int = -(abs_frac.numerator // abs_frac.denominator)
    rem_frac = exact_frac - whole_int
    exact = float(exact_frac)
    whole = float(whole_int)
    remainder = float(rem_frac)
    if abs(remainder) <= 1e-12:
        remainder = 0.0
    return exact, whole, remainder


def compute_corporate_action_adjustment(
    quantity: float,
    average_entry_price: float,
    execution_price: float,
    validated: Mapping[str, Any],
) -> dict[str, Any]:
    """Deterministic position/cost/cash adjustment preserving ledger reconciliation."""
    q0 = float(quantity)
    c0 = float(average_entry_price)
    p0 = float(execution_price)
    raw_num = validated.get("quantity_factor_numerator")
    raw_den = validated.get("quantity_factor_denominator")
    if (
        isinstance(raw_num, int)
        and not isinstance(raw_num, bool)
        and isinstance(raw_den, int)
        and not isinstance(raw_den, bool)
        and raw_num > 0
        and raw_den > 0
    ):
        ratio = Fraction(raw_num, raw_den)
    else:
        ratio = Fraction(Decimal(str(float(validated["quantity_factor"]))))
    pf = float(validated["price_factor"])
    ref_price = float(validated["reference_price"])
    cap_return = float(validated.get("capital_return") or 0.0)
    q_frac_in = Fraction(Decimal(str(q0)))
    exact_frac = q_frac_in * ratio
    if exact_frac >= 0:
        whole_int = exact_frac.numerator // exact_frac.denominator
    else:
        abs_frac = -exact_frac
        whole_int = -(abs_frac.numerator // abs_frac.denominator)
    rem_frac = exact_frac - whole_int
    q_exact = float(exact_frac)
    q1 = float(whole_int)
    q_frac = float(rem_frac)
    if abs(q_frac) <= 1e-12:
        q_frac = 0.0
        rem_frac = Fraction(0)
    cash_frac = float(rem_frac * Fraction(Decimal(str(ref_price))))
    cash_return = float(q_frac_in * Fraction(Decimal(str(cap_return))))
    cash_delta = cash_frac + cash_return
    c1 = (c0 * pf) if abs(q1) > 1e-12 else 0.0
    p1 = p0 * pf
    realized_delta = cash_delta + (q1 * c1 - q0 * c0)
    return {
        "quantity_before": q0,
        "quantity_exact": q_exact,
        "quantity_after": q1,
        "fractional_remainder": q_frac,
        "average_entry_price_before": c0,
        "average_entry_price_after": c1,
        "execution_price_before": p0,
        "execution_price_after": p1,
        "fractional_cash_credit": cash_frac,
        "capital_return_cash_credit": cash_return,
        "cash_delta": cash_delta,
        "realized_pnl_delta": realized_delta,
    }


def read_governed_corporate_actions(
    symbols: Sequence[str],
    start_session: str,
    end_session: str,
    *,
    root: str | os.PathLike[str] | None = None,
    as_of: str | None = None,
    reader: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Query the governed ``tw_corporate_action`` reader once for Taiwan symbols only."""
    tw_symbols = sorted(
        {
            mapped
            for sym in symbols
            for mapped in (taiwan_corporate_action_symbol(sym),)
            if mapped is not None
        }
    )
    if not tw_symbols:
        return {
            "schema_version": "tw_corporate_action_read.v1",
            "actions": [],
            "halt_windows": [],
            "coverage": "no_taiwan_symbols",
        }
    if reader is not None:
        return dict(reader(tw_symbols, start_session, end_session, as_of=as_of))
    from services.source_ingestion.corporate_action_reader import read_corporate_actions

    store_root = resolve_corporate_action_store_root(root)
    return read_corporate_actions(
        store_root, tw_symbols, start_session, end_session, as_of=as_of
    )


_CANONICAL_LIFECYCLE_EVENT_TYPES = frozenset(
    {
        "signal_generation",
        "trade_decision",
        "risk_evaluation",
        "order_submitted",
        "order_accepted",
        "paper_order_simulated",
        "paper_fill_simulated",
        "order_rejection",
        "position_snapshot",
        "paper_futures_settled",
        "paper_margin_call",
        "paper_forced_liquidation",
        CORPORATE_ACTION_ADJUSTED_EVENT_TYPE,
    }
)
_LIFECYCLE_CHAIN_RETENTION_DEFAULT_SECONDS = 35 * 24 * 3600.0
_PILOT_FUTURES_PROFILES: dict[str, dict[str, Any]] = {
    "QFF": {
        "underlying": "2330",
        "multiplier": 100.0,
        "margin_tier": "pct_tier_1",
        "initial_rate": 0.135,
        "maintenance_rate": 0.1035,
        "underlying_kind": "stock",
    },
    "DHF": {
        "underlying": "2317",
        "multiplier": 2000.0,
        "margin_tier": "pct_tier_1",
        "initial_rate": 0.135,
        "maintenance_rate": 0.1035,
        "underlying_kind": "stock",
    },
    "SRF": {
        "underlying": "0050",
        "multiplier": 1000.0,
        "margin_tier": "fixed_20261105",
        "fixed_initial_margin": 8700.0,
        "fixed_maintenance_margin": 6700.0,
        "underlying_kind": "etf",
    },
}
_PILOT_UNDERLYING_TO_CONTRACT: dict[str, str] = {
    "2330": "QFF",
    "2317": "DHF",
    "0050": "SRF",
}
_LIFECYCLE_UUID_NAMESPACE = uuid.UUID("1760784c-c9e0-47eb-b0aa-d37f58d892df")
"""Binding statuses at which the paper runtime must NOT execute signals.

A binding moved to paused / pending_pause / failed / retired (e.g. by an operator
pause or the kill-switch / safe-mode path) must halt order execution as
defense-in-depth — otherwise the execution loop keeps filling orders for a
halted binding. Signals are left on the queue so they can replay on resume.
"""



def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def position_facts_from(positions: Sequence[Mapping[str, Any]], marks: Mapping[str, float]) -> list[dict[str, Any]]:
    """Owner-side helper: the closing positions at their marks, as stamped on the valuation event."""
    rows = []
    for pos in positions:
        symbol = str(pos.get("symbol") or pos.get("instrument_id") or "").strip()
        quantity = _finite_number(pos.get("quantity"))
        if not symbol or quantity is None or abs(quantity) <= 1e-12:
            continue
        multiplier = _finite_number(pos.get("multiplier"))
        multiplier = multiplier if multiplier and multiplier > 0 else 1.0
        price = _finite_number(marks.get(symbol))
        rows.append({"symbol": symbol, "quantity": quantity, "multiplier": multiplier,
                     "mark_price": price,
                     "notional": None if price is None else round(quantity * multiplier * price, 6)})
    return rows

def _iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _as_float(value: str | None, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _finite_float(value: Any, *, field: str, positive: bool = False) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be numeric") from exc
    if not math.isfinite(result):
        raise ValueError(f"{field} must be finite")
    if positive and result <= 0:
        raise ValueError(f"{field} must be positive")
    return result


def _parse_ledger_timestamp(value: Any, *, field: str) -> tuple[str, datetime]:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"paper performance ledger {field} is missing")
    normalized = value.strip()
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            f"paper performance ledger {field} is not a valid timestamp"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(
            f"paper performance ledger {field} must include a timezone"
        )
    return normalized, parsed.astimezone(timezone.utc)


def _parse_iso_utc(value: Any) -> datetime | None:
    try:
        p = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        return (p if p.tzinfo else p.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except Exception:
        return None



def _runtime_context_identity_env(
    context: PantheonRuntimeContext,
    base_env: Mapping[str, str],
) -> dict[str, str]:
    env = dict(base_env)
    updates = {
        "PANTHEON_RUNTIME_BINDING_ID": context.runtime_binding_id,
        "PANTHEON_RUNTIME_ID": context.runtime_id,
        "PANTHEON_DEPLOYMENT_PLAN_ID": context.deployment_plan_id,
        "PANTHEON_DEPLOYMENT_STAGE": context.deployment_stage,
        "PANTHEON_RUNTIME_MODE": context.deployment_stage,
        "PANTHEON_RUNTIME_ROLE": context.runtime_role,
        "PANTHEON_ARTIFACT_ID": context.artifact.artifact_id,
        "PANTHEON_ARTIFACT_VERSION": context.artifact.artifact_version,
        "PANTHEON_ARTIFACT_CHECKSUM": context.artifact.artifact_checksum,
        "PANTHEON_STRATEGY_ID": context.artifact.strategy_id,
        "PANTHEON_CAPITAL_POOL_ID": context.capital.capital_pool_id,
        "PANTHEON_PERSONA_CAPITAL_BINDING_ID": context.capital.persona_capital_binding_id,
        "PANTHEON_ENGINE_BRIDGE_REMOTE": context.bridge.repo,
        "PANTHEON_ENGINE_BRIDGE_SOURCE_PATH": context.bridge.path,
        "PANTHEON_ENGINE_BRIDGE_COMMIT": context.bridge.commit,
        "PANTHEON_RUNTIME_ADAPTER_VERSION": context.bridge.runtime_adapter_version,
        "PANTHEON_TRACE_ID": context.trace.trace_id,
        "PANTHEON_REQUEST_ID": context.trace.correlation_id,
    }
    env.update({key: value for key, value in updates.items() if value})
    return env


def _binding_from_runtime_context(context: PantheonRuntimeContext) -> dict[str, Any]:
    return {
        "binding_id": context.runtime_binding_id,
        "runtime_binding_id": context.runtime_binding_id,
        "runtime_id": context.runtime_id,
        "status": "context_loaded",
        "deployment_mode": context.deployment_stage,
        "deployment_stage": context.deployment_stage,
        "capital_pool_id": context.capital.capital_pool_id,
        "plan_id": context.deployment_plan_id,
        "deployment_plan_id": context.deployment_plan_id,
        "artifact_id": context.artifact.artifact_id,
        "artifact_version": context.artifact.artifact_version,
        "persona_capital_binding_id": context.capital.persona_capital_binding_id,
        "engine_bridge_repo": context.bridge.repo,
        "engine_bridge_path": context.bridge.path,
        "engine_bridge_commit": context.bridge.commit,
        "runtime_adapter_version": context.bridge.runtime_adapter_version,
        "context_source": context.context_source.value,
    }


STATE_SNAPSHOT_MTM_MAX_PER_HOUR_DEFAULT = 4.0
_VOLATILE_STATE_KEY_EXACT = frozenset(
    {"attempted_at", "staged_at", "pair_id", "state_digest", "event_id", "sequence_no", "seq", "seq_no"}
)
_VOLATILE_STATE_KEY_SUFFIXES = ("_at", "_ts", "_timestamp", "_sequence", "_sequence_no")
# Fields whose change is a real state change, not a mark-to-market drift.
_STRUCTURAL_PERFORMANCE_KEYS = (
    "status", "code", "fill_count", "positions", "failed_leg",
    "pnl_snapshot_sent", "drawdown_snapshot_sent",
)
_STRUCTURAL_BOOK_KEYS = (
    "binding_id", "envelope_checksum", "member_id", "checksum", "marks_complete", "since_inception",
)


def _is_volatile_state_key(key: Any) -> bool:
    name = str(key)
    return name in _VOLATILE_STATE_KEY_EXACT or name.endswith(_VOLATILE_STATE_KEY_SUFFIXES)


def _strip_volatile_state(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(k): _strip_volatile_state(v)
            for k, v in value.items()
            if not _is_volatile_state_key(k)
        }
    if isinstance(value, (list, tuple)):
        return [_strip_volatile_state(v) for v in value]
    return value


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _state_change_digest(state: Mapping[str, Any]) -> str:
    """Digest of runtime state with fields that change every tick removed."""
    return _sha256_json(_strip_volatile_state(state))


def _state_structural_digest(state: Mapping[str, Any]) -> str:
    """Digest of fill / position / member-book structure; excludes mark-to-market values."""
    perf = state.get("performance_telemetry") or {}
    books = []
    for book in state.get("member_virtual_books") or []:
        if not isinstance(book, Mapping):
            books.append(book)
            continue
        entry = {k: book.get(k) for k in _STRUCTURAL_BOOK_KEYS}
        entry["fills"] = _strip_volatile_state(book.get("fills") or [])
        entry["fill_gaps"] = _strip_volatile_state(book.get("fill_gaps") or [])
        entry["underlyings"] = sorted(
            str(u.get("symbol")) for u in (book.get("underlyings") or []) if isinstance(u, Mapping)
        )
        books.append(entry)
    payload: dict[str, Any] = {
        "performance": _strip_volatile_state({k: perf.get(k) for k in _STRUCTURAL_PERFORMANCE_KEYS}),
        "books": books,
    }
    if "account_facts" in state:
        payload["account_facts"] = _strip_volatile_state(state.get("account_facts"))
    if "risk_policy_facts" in state:
        payload["risk_policy_facts"] = _strip_volatile_state(state.get("risk_policy_facts"))
    return _sha256_json(payload)


def _runtime_context_snapshot(context: PantheonRuntimeContext | None) -> dict[str, Any]:
    if context is None:
        return {
            "loaded": False,
            "context_source": "unavailable",
            "runtime_binding_id": None,
            "deployment_stage": None,
        }
    return {
        "loaded": True,
        "context_source": context.context_source.value,
        "runtime_binding_id": context.runtime_binding_id,
        "runtime_id": context.runtime_id,
        "deployment_plan_id": context.deployment_plan_id,
        "deployment_stage": context.deployment_stage,
        "runtime_role": context.runtime_role,
        "artifact_id": context.artifact.artifact_id,
        "artifact_version": context.artifact.artifact_version,
        "capital_pool_id": context.capital.capital_pool_id,
        "persona_capital_binding_id": context.capital.persona_capital_binding_id,
        "bridge_repo": context.bridge.repo,
        "bridge_path": context.bridge.path,
        "bridge_commit": context.bridge.commit,
        "runtime_adapter_version": context.bridge.runtime_adapter_version,
        "trace_id": context.trace.trace_id,
        "correlation_id": context.trace.correlation_id,
    }


def _is_installed_bridge_path(p: Any) -> bool:
    return False


def _extract_verified_bridge(binding: Mapping[str, Any]) -> dict[str, str] | None:
    return None


class _Holding:
    def __init__(self, quantity: float = 0.0) -> None:
        self.Quantity = quantity


class _Security:
    def __init__(self, price: float = 100.0) -> None:
        self.Price = price
        self.MarkAsOf: str | None = None
        self.MarkSource: str | None = None
        self.MarkAuthoritative = False


@dataclass
class OrderEvent:
    event_type: str
    symbol: str
    quantity: float
    fill_price: float
    action: str
    submitted_to_broker: bool = False
    broker_submission_status: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_iso_now)
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "symbol": self.symbol,
            "quantity": self.quantity,
            "fill_price": self.fill_price,
            "action": self.action,
            "submitted_to_broker": self.submitted_to_broker,
            "created_at": self.created_at,
        }
        if self.broker_submission_status:
            payload["broker_submission_status"] = self.broker_submission_status
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        return payload


class PaperExecutionAlgorithm:
    """Small LEAN-like surface used by the executor for paper fills."""

    def __init__(
        self,
        *,
        initial_cash: float | None = None,
        default_price: float = 100.0,
        event_sink: Callable[[OrderEvent], None] | None = None,
        deployment_stage: str = "paper",
        bracket_order_execution_enabled: bool = True,
        state_path: str | None = None,
        durable_fill_publication: bool = False,
        persona_binding_id: str | None = None,
        risk_policy: RiskPolicy | Mapping[str, Any] | None = None,
        risk_policy_id: str | None = None,
        risk_policy_ref: str | None = None,
        risk_policy_loader: Callable[[str], RiskPolicy | Mapping[str, Any]] | None = None,
        capital_pool_id: str | None = None,
        capital_pool_reader: Callable[[str], Any] | None = None,
        binding_resolver: Any = None,
        signal_store: Any = None,
        broker_fee_per_contract_per_side: float = 0.0,
        futures_costs_enabled: bool = True,
        in_process_broker: bool = False,
        holidays: Iterable[Any] | None = None,
    ) -> None:
        self._durable_fill_publication = bool(durable_fill_publication)
        self._pending_fill_publications: list[dict[str, Any]] = []
        # No default amount: without an explicit value the ledger is unfunded until the
        # capital pool budget is read (``_ensure_starting_cash``) or a saved ledger loads.
        self._starting_cash_resolved = initial_cash is not None
        self._starting_cash_error: str | None = None
        self._initial_cash = (
            _finite_float(initial_cash, field="initial_cash", positive=True)
            if initial_cash is not None
            else 0.0
        )
        self._cash = self._initial_cash
        self._default_price = _finite_float(
            default_price,
            field="default_price",
            positive=True,
        )
        self._event_sink = event_sink
        self.DeploymentStage = str(deployment_stage or "paper").strip().lower()
        self.BracketOrderExecutionEnabled = bool(bracket_order_execution_enabled)
        self.Portfolio: dict[str, _Holding] = {}
        self.Securities: dict[str, _Security] = {}
        self._open_bracket_orders: list[dict[str, Any]] = []
        self._current_signal_metadata: dict[str, Any] = {}
        self._drained_signal_contexts: list[dict[str, Any]] = []
        self._after_signal_context_hook: Callable[[], None] | None = None
        self._last_futures_mark_diagnostic: dict[str, Any] | None = None
        self._active_episodes: dict[str, str] = {}
        self._last_fill_episode_id: str | None = None
        self._reversal_info: dict[str, Any] | None = None
        self._fill_count = 0
        self._ledger_started_at = _iso_now()
        self._first_fill_at: str | None = None
        self._last_fill_at: str | None = None
        self._performance_window_state: dict[str, Any] = {}
        self._pending_performance_pair: dict[str, Any] | None = None
        self._performance_binding_id: str | None = None
        self._paper_account: dict[str, str] | None = None
        self._binding_lineage: list[str] = []
        self._fill_replay: dict[str, Any] | None = None
        self._default_persona_binding_id: str | None = (
            str(persona_binding_id).strip() if persona_binding_id else None
        )
        self._instrument_positions: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._realized_pnl: float = 0.0
        self._total_costs: float = 0.0
        self._injected_equity_capital: float = 0.0
        self._margin_call_active: bool = False
        self._margin_call_since: str | None = None
        self._last_futures_mark_session_date: str | None = None
        self._settled_futures_contracts: set[str] = set()
        self._applied_corporate_action_ids: list[str] = []
        # Units of each applied action (capped) so a fill priced before an
        # ex-date that the book already applied is booked in post-action units.
        self._applied_corporate_action_units: list[dict[str, Any]] = []
        self._last_commit_event_price: tuple[str, int, float] | None = None
        self._corporate_action_refusals: list[dict[str, Any]] = []
        self._session_clock: Callable[[], datetime] | None = None
        self._broker_fee_per_contract_per_side: float = float(
            broker_fee_per_contract_per_side
        )
        self._futures_costs_enabled: bool = bool(futures_costs_enabled)
        self._in_process_broker: bool = bool(in_process_broker)
        self._holidays_override: tuple[Any, ...] | None = (
            tuple(holidays) if holidays is not None else None
        )
        self._configured_risk_policy: RiskPolicy | None = None
        resolved_init_ref = str(risk_policy_ref or risk_policy_id or "").strip()
        self._configured_risk_policy_id: str | None = resolved_init_ref or None
        self._risk_policy_loader: Callable[[str], RiskPolicy | Mapping[str, Any]] = (
            risk_policy_loader or load_risk_policy
        )
        self._capital_pool_id: str | None = (
            str(capital_pool_id).strip() if capital_pool_id else None
        )
        self._capital_pool_reader: Callable[[str], Any] | None = capital_pool_reader
        self._binding_resolver: Any = binding_resolver
        self._signal_store: Any = signal_store
        self._bound_runtime_binding: dict[str, Any] | None = None
        self._last_risk_gate_result: dict[str, Any] | None = None
        self._order_reservations: dict[str, dict[str, Any]] = {}
        self._completed_signal_submissions: dict[str, dict[str, Any]] = {}
        self._uncertain_broker_submissions: dict[str, dict[str, Any]] = {}
        self._last_submission_outcome: dict[str, Any] | None = None
        self._ledger_fill_history: list[dict[str, Any]] = []
        # Published book: replaced only after the ledger file write succeeded.
        self._ledger_revision: int | None = None
        self._published_book: dict[str, Any] | None = None
        # Taiwan session date -> traded notional; None = unknown (old ledger file) until a bind fills it.
        self._turnover_by_session: dict[str, float] | None = {}
        self._member_virtual_books: Any = None
        if risk_policy is not None:
            self.SetRiskPolicy(risk_policy)
        self._state_binding_error: str | None = None
        # Paper pool drawdown ladder state (SD_PAPER_RISK_MANAGEMENT 3.2): lives in the performance ledger
        # state file, so it survives a worker restart and a binding replacement of the same pool.
        self._drawdown_ladder: dict[str, Any] | None = None
        self._gate_ladder_note: dict[str, Any] | None = None
        self._loaded_state_missing_binding_id = False
        self._state_path = Path(state_path) if state_path else None
        if self._state_path is not None:
            sweep_stale_temp_siblings(self._state_path)
        self._state_error: str | None = None
        self._state_load_error: str | None = None
        self._load_state()

    @staticmethod
    def _taiwan_underlying_key(symbol: str) -> tuple[str, str] | None:
        raw = str(symbol or "").strip()
        if "." not in raw:
            return None
        try:
            return normalize_taiwan_symbol(raw)
        except Exception:
            return None

    def _resolve_holding_symbol(self, symbol: str) -> str:
        target = str(symbol)
        tw_key = self._taiwan_underlying_key(target)
        if tw_key is None:
            return target
        for existing_symbol, holding in self.Portfolio.items():
            if self._taiwan_underlying_key(existing_symbol) == tw_key and holding.Quantity != 0:
                return existing_symbol
        if target in self.Portfolio:
            return target
        for existing_symbol in self.Portfolio:
            if self._taiwan_underlying_key(existing_symbol) == tw_key:
                return existing_symbol
        return target

    def _taiwan_underlying_holding_quantity(self, native: str, exchange: str) -> float:
        total = 0.0
        for existing_symbol, holding in self.Portfolio.items():
            if self._taiwan_underlying_key(existing_symbol) == (native, exchange):
                total += _finite_float(
                    holding.Quantity,
                    field="Taiwan current holding quantity",
                )
        return total

    def _holding(self, symbol: str) -> _Holding:
        resolved = self._resolve_holding_symbol(symbol)
        return self.Portfolio.setdefault(resolved, _Holding())

    def _security(self, symbol: str) -> _Security:
        return self.Securities.setdefault(symbol, _Security(price=self._default_price))

    def EnsureSecurity(self, symbol: str) -> _Security:  # noqa: N802
        """Expose deterministic paper pricing for executor price lookups."""
        return self._security(str(symbol))

    def SetSecurityPrice(  # noqa: N802
        self,
        symbol: str,
        price: float,
        *,
        as_of: str | None = None,
        source: str = "runtime_price",
        authoritative: bool = False,
    ) -> None:
        validated_price = _finite_float(
            price,
            field="security price",
            positive=True,
        )
        security = self._security(str(symbol))
        security.Price = validated_price
        security.MarkAsOf = str(as_of) if as_of else None
        security.MarkSource = str(source) if source else None
        security.MarkAuthoritative = bool(authoritative and as_of and source)
        self._update_instrument_marks_for_symbol(
            str(symbol),
            validated_price,
            as_of=as_of,
            source=source,
        )

    def SetSecurityMark(  # noqa: N802
        self,
        symbol: str,
        price: float,
        *,
        as_of: str | None,
        source: str,
    ) -> None:
        self.SetSecurityPrice(
            symbol,
            price,
            as_of=as_of,
            source=source,
            authoritative=True,
        )

    def _has_open_or_pending_stock_futures(self) -> bool:
        return any(
            pos.get("kind") == "stock_future"
            and (
                abs(float(pos.get("quantity", 0.0))) > 1e-12
                or pos.get("status") == "settlement_pending"
            )
            for pos in self._instrument_positions.values()
        )

    def _open_active_stock_future_contracts(self) -> list[str]:
        return sorted(
            inst_id
            for (_b_id, _norm_u, inst_id), pos in self._instrument_positions.items()
            if pos.get("kind") == "stock_future"
            and abs(float(pos.get("quantity", 0.0))) > 1e-12
            and pos.get("status") != "settlement_pending"
        )

    def futures_mark_diagnostic(self) -> dict[str, Any] | None:
        if self._last_futures_mark_diagnostic is None:
            return None
        return json.loads(json.dumps(self._last_futures_mark_diagnostic))

    def SetCurrentSignalContext(self, metadata: dict[str, Any] | None) -> None:  # noqa: N802
        ctx = dict(metadata or {})
        self._current_signal_metadata = ctx
        if ctx:
            recorded = dict(ctx)
            recorded["_had_open_futures_before_signal"] = (
                self._has_open_or_pending_stock_futures()
            )
            self._drained_signal_contexts.append(recorded)
            if len(self._drained_signal_contexts) > 256:
                self._drained_signal_contexts = self._drained_signal_contexts[-256:]

    def ClearCurrentSignalContext(self) -> None:  # noqa: N802
        self._current_signal_metadata = {}
        if callable(self._after_signal_context_hook):
            self._after_signal_context_hook()

    def SetRiskPolicy(self, policy: RiskPolicy | Mapping[str, Any] | None) -> None:  # noqa: N802
        if policy is None:
            self._configured_risk_policy = None
            return
        if isinstance(policy, RiskPolicy):
            self._configured_risk_policy = policy
            return
        if isinstance(policy, Mapping):
            self._configured_risk_policy = RiskPolicy.from_mapping(policy)
            return
        raise TypeError(f"Unsupported risk_policy type: {type(policy).__name__}")

    def SetRiskPolicyRef(self, ref: str | None) -> None:  # noqa: N802
        cleaned = str(ref or "").strip()
        self._configured_risk_policy_id = cleaned or None

    def SetCapitalPoolReader(self, reader: Callable[[str], Any] | None) -> None:  # noqa: N802
        self._capital_pool_reader = reader

    def BindRuntimeBinding(self, binding: Mapping[str, Any] | None) -> None:  # noqa: N802
        if not isinstance(binding, Mapping):
            self._bound_runtime_binding = None
            return
        self._bound_runtime_binding = dict(binding)
        pool_id = str(binding.get("capital_pool_id") or "").strip()
        if pool_id:
            self._capital_pool_id = pool_id

    def _find_order_reservation_key(self, identifier: str | None) -> str | None:
        clean_id = str(identifier or "").strip()
        if not clean_id:
            return None
        if clean_id in self._order_reservations:
            return clean_id
        for key, item in self._order_reservations.items():
            if item.get("signal_id") == clean_id or item.get("reservation_id") == clean_id:
                return key
        return None

    def reserve_order(
        self,
        reservation_id: str,
        *,
        symbol: str,
        side: str,
        quantity: float,
        price: float | None = None,
        instrument_id: str | None = None,
        kind: str | None = None,
        multiplier: float | None = None,
        signal_id: str | None = None,
        decision_id: str | None = None,
        is_risk_reducing: bool | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Register an idempotent in-flight order reservation for cash, margin, exposure or holdings."""
        clean_id = str(reservation_id or signal_id or decision_id or "").strip()
        if not clean_id:
            raise ValueError("reservation_id is required")
        clean_sig = str(signal_id or clean_id).strip()
        if clean_id in self._completed_signal_submissions or clean_sig in self._completed_signal_submissions:
            done_rec = self._completed_signal_submissions.get(clean_id) or self._completed_signal_submissions[clean_sig]
            return {
                **done_rec,
                "reservation_id": clean_id,
                "signal_id": clean_sig,
                "duplicate_retry": True,
                "reserved": False,
            }
        existing_key = self._find_order_reservation_key(clean_id) or self._find_order_reservation_key(clean_sig)
        if existing_key is not None:
            existing = dict(self._order_reservations[existing_key])
            existing["duplicate_retry"] = True
            existing["idempotent_reservation"] = True
            existing["reserved"] = True
            return existing

        meta = dict(metadata or {})
        norm_u = self._normalise_underlying_symbol(symbol, meta)
        parsed_sym = self._try_parse_instrument_id(str(symbol))
        resolved_inst = str(
            instrument_id
            or meta.get("instrument_id")
            or (parsed_sym["instrument_id"] if parsed_sym else f"eq:{norm_u}")
        ).strip()
        clean_kind = str(
            kind
            or meta.get("kind")
            or ("stock_future" if resolved_inst.startswith("ssf:") else "cash_share")
        ).strip().lower()
        clean_side = str(side or "buy").strip().lower()
        qty = abs(float(quantity))
        mult = float(multiplier if multiplier is not None and float(multiplier) > 0 else (meta.get("multiplier") or 1.0))
        ref_px = float(price) if (price is not None and float(price) > 0) else 0.0
        if ref_px <= 0:
            sec = self.Securities.get(str(symbol))
            if sec is not None and float(sec.Price) > 0:
                ref_px = float(sec.Price)

        binding_id = self._resolve_persona_binding_id(meta.get("binding_id"))
        pos_key = (binding_id, norm_u, resolved_inst)
        existing_pos = self._instrument_positions.get(pos_key)
        q_before = float(existing_pos.get("quantity", 0.0)) if existing_pos else 0.0
        if clean_kind == "cash_share" and existing_pos is None:
            try:
                native, exchange = normalize_taiwan_symbol(symbol)
                q_before = self._taiwan_underlying_holding_quantity(native, exchange)
            except Exception:
                q_before = float(self._holding(symbol).Quantity)

        if is_risk_reducing is None:
            is_reducing = bool(
                meta.get("close_leg")
                or meta.get("reason_code") == "close_leg"
                or (q_before > 0 and clean_side == "sell" and qty <= q_before + 1e-9)
                or (q_before < 0 and clean_side == "buy" and qty <= abs(q_before) + 1e-9)
            )
        else:
            is_reducing = bool(is_risk_reducing)

        notional = qty * mult * ref_px
        signed_notional = notional if clean_side == "buy" else -notional
        cash_res = 0.0
        margin_res = 0.0
        holding_res = 0.0
        if is_reducing:
            holding_res = qty
        else:
            if clean_kind == "cash_share" and clean_side == "buy" and qty > 0 and ref_px > 0:
                cash_res = float(buy_cash_required(symbol, int(round(qty)), ref_px))
            elif clean_kind == "stock_future" and qty > 0 and ref_px > 0:
                parsed_inst = self._try_parse_instrument_id(resolved_inst)
                contract = (parsed_inst or {}).get("contract") or meta.get("contract")
                m_info = self.compute_futures_margin_per_contract(
                    contract,
                    ref_px,
                    multiplier=mult,
                    underlying=norm_u,
                    metadata=meta,
                )
                margin_res = qty * float(m_info["initial_margin_per_contract"])

        record = {
            "reservation_id": clean_id,
            "signal_id": clean_sig,
            "decision_id": str(decision_id or meta.get("decision_id") or ""),
            "symbol": str(symbol),
            "underlying": norm_u,
            "instrument_id": resolved_inst,
            "kind": clean_kind,
            "side": clean_side,
            "direction": "SHORT" if clean_side == "sell" else "LONG",
            "quantity": qty,
            "units": int(round(qty)),
            "multiplier": mult,
            "price": ref_px,
            "notional": round(notional, 6),
            "gross_notional": round(0.0 if is_reducing else notional, 6),
            "signed_net_notional": round(0.0 if is_reducing else signed_notional, 6),
            "cash_reserved": round(cash_res, 6),
            "margin_reserved": round(margin_res, 6),
            "holding_quantity_reserved": round(holding_res, 6),
            "is_risk_reducing": is_reducing,
            "reserved": True,
            "duplicate_retry": False,
        }
        self._order_reservations[clean_id] = record
        return dict(record)

    def release_order_reservation(self, reservation_id: str | None) -> dict[str, Any] | None:
        """Release an active order reservation by reservation_id or signal_id."""
        clean_id = str(reservation_id or "").strip()
        if not clean_id:
            return None
        popped = self._order_reservations.pop(clean_id, None)
        if popped is not None:
            return popped
        for key, item in list(self._order_reservations.items()):
            if item.get("signal_id") == clean_id or item.get("reservation_id") == clean_id:
                return self._order_reservations.pop(key, None)
        for key, item in list(self._order_reservations.items()):
            if item.get("decision_id") == clean_id:
                return self._order_reservations.pop(key, None)
        return None

    def _release_current_signal_reservation(self, signal_id: str | None = None) -> dict[str, Any] | None:
        """Release any active reservation bound to ``signal_id`` or matching signal/reservation context."""
        clean_sig = str(signal_id or "").strip()
        released = self.release_order_reservation(clean_sig) if clean_sig else None
        ctx_sig = str(self._current_signal_metadata.get("signal_id") or "").strip()
        ctx_res = str(self._current_signal_metadata.get("reservation_id") or "").strip()
        if not clean_sig:
            for candidate in (ctx_res, ctx_sig):
                if candidate:
                    extra = self.release_order_reservation(candidate)
                    if released is None:
                        released = extra
        elif not ctx_sig or ctx_sig == clean_sig or ctx_res == clean_sig:
            for candidate in (ctx_res, ctx_sig):
                if candidate and candidate != clean_sig:
                    extra = self.release_order_reservation(candidate)
                    if released is None:
                        released = extra
        return released

    def _resolve_reservation_exclude_ids(
        self,
        exclude_id: str | None = None,
        *,
        include_context_fallback: bool = False,
    ) -> set[str]:
        clean_excl = str(exclude_id or "").strip()
        excl_ids: set[str] = {clean_excl} if clean_excl else set()
        ctx_sig = str(self._current_signal_metadata.get("signal_id") or "").strip()
        ctx_res = str(self._current_signal_metadata.get("reservation_id") or "").strip()
        if clean_excl:
            if not ctx_sig or ctx_sig == clean_excl or ctx_res == clean_excl:
                if ctx_sig:
                    excl_ids.add(ctx_sig)
                if ctx_res:
                    excl_ids.add(ctx_res)
        elif include_context_fallback:
            if ctx_sig:
                excl_ids.add(ctx_sig)
            if ctx_res:
                excl_ids.add(ctx_res)
        if excl_ids:
            for rec in self._order_reservations.values():
                r_id = str(rec.get("reservation_id") or "").strip()
                s_id = str(rec.get("signal_id") or "").strip()
                if (r_id and r_id in excl_ids) or (s_id and s_id in excl_ids):
                    if r_id:
                        excl_ids.add(r_id)
                    if s_id:
                        excl_ids.add(s_id)
        return excl_ids

    def active_order_reservations(self, *, exclude_id: str | None = None) -> list[dict[str, Any]]:
        """Return active competing order reservations excluding ``exclude_id``."""
        excl_ids = self._resolve_reservation_exclude_ids(
            exclude_id,
            include_context_fallback=False,
        )
        result: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        def _collect(item: Mapping[str, Any]) -> None:
            res_id = str(
                item.get("reservation_id")
                or item.get("signal_id")
                or item.get("client_order_id")
                or ""
            ).strip()
            sig_id = str(item.get("signal_id") or "").strip()
            cli_id = str(item.get("client_order_id") or "").strip()
            if (
                (res_id and res_id in excl_ids)
                or (sig_id and sig_id in excl_ids)
                or (cli_id and cli_id in excl_ids)
            ):
                return
            if res_id and res_id in seen_ids:
                return
            if res_id:
                seen_ids.add(res_id)
            norm_u = self._normalise_underlying_symbol(
                str(item.get("underlying") or item.get("symbol") or item.get("instrument_id") or ""),
                item,
            )
            is_red = bool(
                item.get("is_risk_reducing")
                or item.get("close_leg")
                or item.get("reason_code") == "close_leg"
            )
            side_val = str(item.get("side") or item.get("action") or "buy").strip().lower()
            dir_val = str(item.get("direction") or ("SHORT" if side_val == "sell" else "LONG")).strip().upper()
            kind_val = str(
                item.get("kind")
                or ("stock_future" if str(item.get("instrument_id") or "").startswith("ssf:") else "cash_share")
            ).strip().lower()
            qty_val = abs(float(item.get("quantity") if item.get("quantity") is not None else (item.get("units") or 0.0)))
            mult_val = float(item.get("multiplier") if item.get("multiplier") is not None else (item.get("unit") or 1.0))
            px_val = float(item.get("price") if item.get("price") is not None else (item.get("mark_price") or 0.0))
            raw_n = item.get("gross_notional") if item.get("gross_notional") is not None else item.get("notional")
            notional_val = abs(float(raw_n)) if raw_n is not None else (qty_val * mult_val * px_val)
            signed_val = -notional_val if (dir_val == "SHORT" or side_val == "sell") else notional_val
            raw_c = item.get("cash_reserved") if item.get("cash_reserved") is not None else item.get("cash_required")
            if raw_c is not None:
                cash_val = max(0.0, float(raw_c))
            elif not is_red and kind_val == "cash_share" and side_val == "buy" and qty_val > 0 and px_val > 0:
                cash_val = float(buy_cash_required(norm_u or "0000", int(round(qty_val)), px_val))
            else:
                cash_val = 0.0
            raw_m = item.get("margin_reserved") if item.get("margin_reserved") is not None else item.get("margin_required")
            margin_val = max(0.0, float(raw_m or 0.0))
            hold_res = float(item.get("holding_quantity_reserved") or (qty_val if is_red else 0.0))
            result.append(
                {
                    "reservation_id": res_id or f"res-{len(result) + 1}",
                    "signal_id": sig_id,
                    "underlying": norm_u,
                    "instrument_id": str(item.get("instrument_id") or (f"eq:{norm_u}" if norm_u else "")),
                    "kind": kind_val,
                    "side": side_val,
                    "direction": dir_val,
                    "quantity": qty_val,
                    "units": int(round(qty_val)),
                    "multiplier": mult_val,
                    "price": px_val,
                    "gross_notional": 0.0 if is_red else notional_val,
                    "signed_net_notional": 0.0 if is_red else signed_val,
                    "cash_reserved": 0.0 if is_red else cash_val,
                    "margin_reserved": 0.0 if is_red else margin_val,
                    "holding_quantity_reserved": hold_res,
                    "is_risk_reducing": is_red,
                }
            )

        for item in self._order_reservations.values():
            _collect(item)
        for ctx_key in ("order_reservations", "competing_reservations", "reservations"):
            raw_ctx_res = self._current_signal_metadata.get(ctx_key)
            if isinstance(raw_ctx_res, Mapping):
                for item in raw_ctx_res.values():
                    if isinstance(item, Mapping):
                        _collect(item)
            elif isinstance(raw_ctx_res, (list, tuple)):
                for item in raw_ctx_res:
                    if isinstance(item, Mapping):
                        _collect(item)
        return result

    def _reserved_close_quantity_for(
        self,
        instrument_id: str,
        underlying: str,
        *,
        side: str,
        exclude_id: str | None = None,
    ) -> float:
        """Sum competing risk-reducing reservation quantities for the same instrument/side."""
        clean_side = str(side or "").strip().lower()
        resolved_exclude = (
            str(
                exclude_id
                or self._current_signal_metadata.get("signal_id")
                or self._current_signal_metadata.get("reservation_id")
                or ""
            ).strip()
            or None
        )
        total = 0.0
        for item in self.active_order_reservations(exclude_id=resolved_exclude):
            if not item.get("is_risk_reducing"):
                continue
            if str(item.get("side") or "").strip().lower() != clean_side:
                continue
            item_inst = str(item.get("instrument_id") or "").strip()
            item_u = str(item.get("underlying") or "").strip()
            if item_inst == instrument_id or (not item_inst.startswith("ssf:") and item_u == underlying):
                total += max(0.0, float(item.get("holding_quantity_reserved") or item.get("quantity") or 0.0))
        return total

    def _record_completed_submission(
        self,
        signal_id: str,
        outcome: Mapping[str, Any],
        *,
        extra_ids: tuple[str | None, ...] = (),
    ) -> dict[str, Any]:
        clean_sig = str(signal_id or "").strip()
        stored = dict(outcome)
        self._last_submission_outcome = stored
        keys: list[str] = [clean_sig] if clean_sig else []
        for candidate in extra_ids:
            c_id = str(candidate or "").strip()
            if c_id and c_id not in keys:
                keys.append(c_id)
        for k in keys:
            self._completed_signal_submissions[k] = stored
            if len(self._completed_signal_submissions) > 2048:
                oldest_key = next(iter(self._completed_signal_submissions))
                self._completed_signal_submissions.pop(oldest_key, None)
        return stored

    def last_submission_outcome(self) -> dict[str, Any] | None:
        return dict(self._last_submission_outcome) if self._last_submission_outcome is not None else None

    def _agora_trader_intent_context(self) -> tuple[bool, str]:
        meta = (
            self._current_signal_metadata
            if isinstance(self._current_signal_metadata, Mapping)
            else {}
        )
        source = str(meta.get("source") or "").strip()
        source_worker = str(meta.get("source_worker") or "").strip()
        decision_id = str(meta.get("decision_id") or "").strip()
        run_id = str(meta.get("run_id") or "").strip()
        explicit_handoff = str(meta.get("agora_handoff_id") or "").strip()
        handoff_id = explicit_handoff
        if not handoff_id and decision_id.startswith("agora-intent:"):
            handoff_id = decision_id[len("agora-intent:"):].strip()
        if not handoff_id and run_id.startswith("agora-intent-"):
            handoff_id = run_id[len("agora-intent-"):].strip()
        is_agora = (
            source == "agora_trader_intent"
            or source_worker == "paper-signal-producer.agora-intent"
            or decision_id.startswith("agora-intent:")
            or bool(explicit_handoff)
        )
        return is_agora, handoff_id

    def _record_agora_risk_gate_rejection(
        self,
        *,
        signal_id: str,
        symbol: str,
        gate_result: Mapping[str, Any],
    ) -> None:
        """Persist one compact binding-store decision record when EvaluateOrderRiskGate rejects an Agora intent."""
        store = getattr(self, "_signal_store", None)
        put_record = getattr(store, "put_decision_record", None)
        if not callable(put_record):
            return
        clean_sig_id = str(signal_id or "").strip()
        if not clean_sig_id:
            return
        is_agora, handoff_id = self._agora_trader_intent_context()
        if not is_agora:
            return
        reason = str(gate_result.get("reason") or "risk_gate_rejected").strip() or "risk_gate_rejected"
        diagnostic = str(gate_result.get("diagnostic") or "").strip()
        if not diagnostic:
            available = gate_result.get("available")
            if isinstance(available, str) and available.strip():
                diagnostic = available.strip()
        detail = (
            f"risk_gate:{reason}: {diagnostic}" if diagnostic else f"risk_gate:{reason}"
        )[:300]
        record: dict[str, Any] = {
            "signal_id": clean_sig_id,
            "handoff_id": handoff_id or None,
            "status": "rejected",
            "stage": "order_risk_gate",
            "reason_code": "broker_rejected",
            "risk_reason": reason,
            "detail": detail,
            "risk_decision_id": str(gate_result.get("decision_id") or ""),
            "symbol": str(symbol),
            "rejected_at": _iso_now(),
        }
        try:
            put_record(f"agora-intent-risk-rejected:{clean_sig_id}", record)
        except Exception as exc:  # noqa: BLE001 - best-effort writeback marker; never break runtime loop
            log.warning(
                "[%s] failed to persist Agora risk-gate rejection record: %s",
                clean_sig_id,
                exc,
            )

    def _active_holidays(self) -> tuple[Any, ...]:
        if self._holidays_override is not None:
            return self._holidays_override
        ctx_holidays = self._current_signal_metadata.get("holidays")
        if isinstance(ctx_holidays, (list, tuple, set, frozenset)):
            return tuple(ctx_holidays)
        return tuple(governed_twse_holidays())

    def _resolve_persona_binding_id(self, explicit_binding_id: str | None = None) -> str:
        if self._paper_account is not None and self._performance_binding_id:
            return self._performance_binding_id
        for candidate in (
            explicit_binding_id,
            self._current_signal_metadata.get("persona_capital_binding_id"),
            self._current_signal_metadata.get("persona_binding_id"),
            self._current_signal_metadata.get("binding_id"),
            self._performance_binding_id,
            self._default_persona_binding_id,
        ):
            cleaned = str(candidate or "").strip()
            if cleaned:
                return cleaned
        return "default_binding"

    @staticmethod
    def _try_parse_instrument_id(value: Any) -> dict[str, Any] | None:
        text = str(value or "").strip()
        if not text or ":" not in text:
            return None
        try:
            return parse_instrument_id(text)
        except Exception:
            return None

    @staticmethod
    def _normalise_underlying_symbol(
        symbol: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        meta = metadata or {}
        for key in ("underlying", "underlying_symbol", "contract_symbol"):
            val = str(meta.get(key) or "").strip()
            if val:
                try:
                    return normalize_underlying_code(val)
                except Exception:
                    return val
        raw = str(symbol or "").strip()
        parsed = PaperExecutionAlgorithm._try_parse_instrument_id(raw)
        if parsed is not None:
            if parsed["kind"] == "cash_share":
                return str(parsed["underlying"])
            contract = str(parsed["contract"])
            if contract in _PILOT_FUTURES_PROFILES:
                return str(_PILOT_FUTURES_PROFILES[contract]["underlying"])
            return contract
        try:
            return normalize_underlying_code(raw)
        except Exception:
            return raw

    @staticmethod
    def _futures_contract_profile(
        contract: str | None,
        *,
        underlying: str | None = None,
        multiplier: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        meta = dict(metadata or {})
        clean_contract = str(contract or "").strip().upper()
        clean_underlying = str(underlying or "").strip().upper()
        if not clean_contract and clean_underlying in _PILOT_UNDERLYING_TO_CONTRACT:
            clean_contract = _PILOT_UNDERLYING_TO_CONTRACT[clean_underlying]
        base = dict(_PILOT_FUTURES_PROFILES.get(clean_contract, {}))
        if not clean_underlying and base.get("underlying"):
            clean_underlying = str(base["underlying"])
        resolved_mult = float(
            multiplier
            if multiplier is not None and float(multiplier) > 0
            else meta.get("multiplier")
            or base.get("multiplier")
            or 2000.0
        )
        margin_tier = str(
            meta.get("margin_tier") or base.get("margin_tier") or "pct_tier_1"
        ).strip()
        fixed_init = meta.get("fixed_initial_margin")
        if fixed_init is None and margin_tier.startswith("fixed"):
            fixed_init = meta.get("initial_margin") or base.get("fixed_initial_margin")
        fixed_maint = meta.get("fixed_maintenance_margin")
        if fixed_maint is None and margin_tier.startswith("fixed"):
            fixed_maint = meta.get("maintenance_margin") or base.get("fixed_maintenance_margin")
        init_rate = meta.get("initial_margin_rate")
        if init_rate is None:
            init_rate = meta.get("initial_rate") or base.get("initial_rate") or 0.135
        maint_rate = meta.get("maintenance_margin_rate")
        if maint_rate is None:
            maint_rate = meta.get("maintenance_rate") or base.get("maintenance_rate") or 0.1035
        underlying_kind = str(
            meta.get("underlying_kind")
            or base.get("underlying_kind")
            or ("etf" if clean_underlying.startswith("00") or clean_contract == "SRF" else "stock")
        )
        return {
            "contract": clean_contract or None,
            "underlying": clean_underlying or None,
            "multiplier": resolved_mult,
            "margin_tier": margin_tier,
            "fixed_initial_margin": float(fixed_init) if fixed_init is not None else None,
            "fixed_maintenance_margin": float(fixed_maint) if fixed_maint is not None else None,
            "initial_rate": float(init_rate),
            "maintenance_rate": float(maint_rate),
            "underlying_kind": underlying_kind,
        }

    @classmethod
    def compute_futures_margin_per_contract(
        cls,
        contract: str | None,
        price: float,
        *,
        multiplier: float | None = None,
        underlying: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, float]:
        """Compute initial and maintenance margin per contract at ``price``."""
        prof = cls._futures_contract_profile(
            contract,
            underlying=underlying,
            multiplier=multiplier,
            metadata=metadata,
        )
        mult = float(prof["multiplier"])
        notional = float(price) * mult
        if prof["fixed_initial_margin"] is not None:
            init_m = float(prof["fixed_initial_margin"])
        else:
            init_m = round(notional * float(prof["initial_rate"]), 6)
        if prof["fixed_maintenance_margin"] is not None:
            maint_m = float(prof["fixed_maintenance_margin"])
        else:
            maint_m = round(notional * float(prof["maintenance_rate"]), 6)
        return {
            "multiplier": mult,
            "notional_per_contract": notional,
            "initial_margin_per_contract": init_m,
            "maintenance_margin_per_contract": maint_m,
        }

    @classmethod
    def max_contracts_for_capital(
        cls,
        contract: str,
        price: float,
        capital: float,
        *,
        multiplier: float | None = None,
        underlying: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> int:
        margin_info = cls.compute_futures_margin_per_contract(
            contract,
            price,
            multiplier=multiplier,
            underlying=underlying,
            metadata=metadata,
        )
        init_m = margin_info["initial_margin_per_contract"]
        if init_m <= 0 or capital <= 0:
            return 0
        return int(math.floor(float(capital) / init_m))

    def _update_instrument_marks_for_symbol(
        self,
        symbol: str,
        price: float,
        *,
        as_of: str | None = None,
        source: str | None = None,
    ) -> None:
        raw = str(symbol or "").strip()
        parsed = self._try_parse_instrument_id(raw)
        try:
            norm_u = self._normalise_underlying_symbol(raw)
        except Exception:
            norm_u = raw
        for (b_id, u_code, inst_id), pos in self._instrument_positions.items():
            if abs(float(pos.get("quantity", 0.0))) <= 1e-12 and pos.get("status") != "settlement_pending":
                continue
            if parsed is not None and inst_id == parsed["instrument_id"]:
                self._apply_mark_to_position(pos, price, as_of=as_of, source=source)
            elif parsed is None and pos.get("kind") == "cash_share" and (
                u_code == norm_u or pos.get("symbol") == raw or inst_id == f"eq:{norm_u}"
            ):
                self._apply_mark_to_position(pos, price, as_of=as_of, source=source)

    def _apply_mark_to_position(
        self,
        pos: dict[str, Any],
        price: float,
        *,
        as_of: str | None = None,
        source: str | None = None,
    ) -> None:
        pos["mark_price"] = float(price)
        if as_of is not None:
            pos["mark_as_of"] = str(as_of)
        if source is not None:
            pos["mark_source"] = str(source)
        qty = float(pos.get("quantity", 0.0))
        mult = float(pos.get("multiplier", 1.0))
        avg_entry = float(pos.get("average_entry_price", 0.0))
        if abs(qty) <= 1e-12:
            pos["unrealized_pnl"] = 0.0
            pos["initial_margin_reserved"] = 0.0
            pos["maintenance_margin_required"] = 0.0
            return
        pos["unrealized_pnl"] = qty * mult * (float(price) - avg_entry)
        if pos.get("kind") == "stock_future":
            margin_info = self.compute_futures_margin_per_contract(
                pos.get("contract"),
                float(price),
                multiplier=mult,
                underlying=pos.get("normalised_underlying"),
                metadata=pos,
            )
            pos["initial_margin_per_contract"] = margin_info["initial_margin_per_contract"]
            pos["maintenance_margin_per_contract"] = margin_info["maintenance_margin_per_contract"]
            pos["initial_margin_reserved"] = abs(qty) * margin_info["initial_margin_per_contract"]
            pos["maintenance_margin_required"] = abs(qty) * margin_info["maintenance_margin_per_contract"]

    @property
    def instrument_positions(self) -> dict[tuple[str, str, str], dict[str, Any]]:
        """Active positions keyed by ``(persona_binding_id, normalised_underlying, instrument_id)``."""
        return {
            key: dict(pos)
            for key, pos in self._instrument_positions.items()
            if abs(float(pos.get("quantity", 0.0))) > 1e-12
            or pos.get("status") == "settlement_pending"
        }

    def get_instrument_position(
        self,
        instrument_id: str,
        *,
        underlying: str | None = None,
        persona_binding_id: str | None = None,
    ) -> dict[str, Any] | None:
        target_inst = str(instrument_id or "").strip()
        binding_filter = (
            str(persona_binding_id).strip() if persona_binding_id is not None else None
        )
        underlying_filter = (
            self._normalise_underlying_symbol(underlying)
            if underlying is not None
            else None
        )
        for (b_id, norm_u, inst_id), pos in self._instrument_positions.items():
            if inst_id != target_inst:
                continue
            if binding_filter is not None and b_id != binding_filter:
                continue
            if underlying_filter is not None and norm_u != underlying_filter:
                continue
            return dict(pos)
        return None

    def exposure_by_underlying(
        self,
        underlying: str,
        *,
        persona_binding_id: str | None = None,
    ) -> dict[str, Any]:
        """Report per-instrument exposure and net delta in shares (``Σ q × multiplier``)."""
        norm_u = self._normalise_underlying_symbol(underlying)
        binding_filter = (
            str(persona_binding_id).strip() if persona_binding_id is not None else None
        )
        instruments: dict[str, dict[str, Any]] = {}
        net_delta_shares = 0.0
        gross_notional = 0.0
        net_notional = 0.0
        for (b_id, u_code, inst_id), pos in sorted(self._instrument_positions.items()):
            if u_code != norm_u:
                continue
            if binding_filter is not None and b_id != binding_filter:
                continue
            qty = float(pos.get("quantity", 0.0))
            if abs(qty) <= 1e-12 and pos.get("status") != "settlement_pending":
                continue
            mult = float(pos.get("multiplier", 1.0))
            mark = float(pos.get("mark_price", 0.0))
            delta_shares = qty * mult
            signed_notional = delta_shares * mark
            abs_notional = abs(delta_shares) * mark
            net_delta_shares += delta_shares
            gross_notional += abs_notional
            net_notional += signed_notional
            instruments[inst_id] = {
                "key": (b_id, u_code, inst_id),
                "persona_binding_id": b_id,
                "normalised_underlying": u_code,
                "instrument_id": inst_id,
                "kind": pos.get("kind"),
                "contract": pos.get("contract"),
                "contract_month": pos.get("contract_month"),
                "quantity": qty,
                "multiplier": mult,
                "delta_shares": delta_shares,
                "average_entry_price": float(pos.get("average_entry_price", 0.0)),
                "mark_price": mark,
                "notional": abs_notional,
                "signed_notional": signed_notional,
                "unrealized_pnl": float(pos.get("unrealized_pnl", 0.0)),
                "realized_pnl": float(pos.get("realized_pnl", 0.0)),
                "costs": float(pos.get("costs", 0.0)),
                "initial_margin_reserved": float(pos.get("initial_margin_reserved", 0.0)),
                "maintenance_margin_required": float(pos.get("maintenance_margin_required", 0.0)),
                "status": pos.get("status", "open"),
            }
        return {
            "persona_binding_id": binding_filter or self._resolve_persona_binding_id(),
            "normalised_underlying": norm_u,
            "instruments": instruments,
            "net_delta_shares": net_delta_shares,
            "gross_notional": gross_notional,
            "net_notional": net_notional,
        }

    def underlying_exposure_summary(
        self,
        underlying: str,
        *,
        persona_binding_id: str | None = None,
    ) -> dict[str, Any]:
        return self.exposure_by_underlying(
            underlying,
            persona_binding_id=persona_binding_id,
        )

    def ledger_reconciliation_snapshot(self) -> dict[str, Any]:
        """Compute cash, realized, unrealized, costs, equity, and margin totals."""
        equity_holdings_value = 0.0
        futures_unrealized = 0.0
        total_unrealized = 0.0
        margin_reserved = 0.0
        maintenance_required = 0.0
        gross_notional = 0.0
        signed_net_notional = 0.0
        for pos in self._instrument_positions.values():
            qty = float(pos.get("quantity", 0.0))
            if abs(qty) <= 1e-12:
                continue
            mult = float(pos.get("multiplier", 1.0))
            mark = float(pos.get("mark_price", 0.0))
            avg_entry = float(pos.get("average_entry_price", 0.0))
            unreal = qty * mult * (mark - avg_entry)
            pos["unrealized_pnl"] = unreal
            total_unrealized += unreal
            signed_notional = qty * mult * mark
            gross_notional += abs(signed_notional)
            signed_net_notional += signed_notional
            if pos.get("kind") == "stock_future":
                futures_unrealized += unreal
                margin_reserved += float(pos.get("initial_margin_reserved", 0.0))
                maintenance_required += float(pos.get("maintenance_margin_required", 0.0))
            else:
                equity_holdings_value += qty * mult * mark

        effective_cash = float(self._cash) - float(self._injected_equity_capital)
        equity = effective_cash + equity_holdings_value + futures_unrealized
        realized = float(self._realized_pnl)
        costs = float(self._total_costs)
        total_pnl = realized + total_unrealized - costs
        free_margin = equity - margin_reserved
        return {
            "initial_cash": float(self._initial_cash),
            "cash": float(self._cash),
            "realized_pnl": realized,
            "unrealized_pnl": total_unrealized,
            "costs": costs,
            "total_pnl": total_pnl,
            "equity": equity,
            "equity_minus_initial_cash": equity - float(self._initial_cash),
            "margin_reserved": margin_reserved,
            "free_margin": free_margin,
            "maintenance_margin_required": maintenance_required,
            "margin_to_equity": (margin_reserved / equity) if equity > 0 else 0.0,
            "gross_notional": gross_notional,
            "net_notional": abs(signed_net_notional),
            "signed_net_notional": signed_net_notional,
            "margin_call_active": bool(self._margin_call_active),
            "futures_mark_diagnostic": self.futures_mark_diagnostic(),
        }

    def assert_ledger_reconciliation(self) -> dict[str, Any]:
        snap = self.ledger_reconciliation_snapshot()
        lhs = snap["equity"] - snap["initial_cash"]
        rhs = snap["realized_pnl"] + snap["unrealized_pnl"] - snap["costs"]
        if not math.isclose(lhs, rhs, rel_tol=0.0, abs_tol=1e-5):
            raise AssertionError(
                f"Paper ledger reconciliation failed: equity - initial_cash ({lhs:.6f}) != "
                f"realized + unrealized - costs ({rhs:.6f}); snapshot={snap}"
            )
        return snap

    def _resolve_active_risk_policy(self) -> RiskPolicy:
        if self._configured_risk_policy is not None:
            return self._configured_risk_policy
        binding: Mapping[str, Any] | None = self._bound_runtime_binding
        if self._binding_resolver is not None:
            resolver_fn = getattr(self._binding_resolver, "resolve", None)
            if callable(resolver_fn):
                resolved_b = resolver_fn()
                if isinstance(resolved_b, Mapping):
                    binding = resolved_b
            elif callable(self._binding_resolver):
                resolved_b = self._binding_resolver()
                if isinstance(resolved_b, Mapping):
                    binding = resolved_b
        bound_policy = resolve_bound_pool_risk_policy(
            capital_pool_id=self._capital_pool_id,
            binding=binding,
            capital_pool_reader=self._capital_pool_reader,
            risk_policy_ref=self._configured_risk_policy_id,
            risk_policy_loader=self._risk_policy_loader,
        )
        if bound_policy is None:
            raise RiskPolicyError("no active risk policy is bound to the capital pool")
        if str(bound_policy.status).strip().lower() != "active":
            raise RiskPolicyError(
                f"bound risk policy {bound_policy.risk_policy_id!r} is not active"
            )
        return bound_policy

    def _ensure_starting_cash(self) -> None:
        """Fund an unfunded, fill-free ledger from the capital pool budget or raise."""
        if self._starting_cash_resolved:
            return
        binding: Mapping[str, Any] | None = self._bound_runtime_binding
        resolver = self._binding_resolver
        if resolver is not None:
            resolve_fn = getattr(resolver, "resolve", None) or (resolver if callable(resolver) else None)
            if callable(resolve_fn):
                resolved_b = resolve_fn()
                if isinstance(resolved_b, Mapping):
                    binding = resolved_b
        pool_id = str(
            (dict(binding).get("capital_pool_id") if binding else None)
            or self._capital_pool_id
            or os.getenv("PANTHEON_CAPITAL_POOL_ID", "")
        ).strip()
        pool: Any = None
        if not pool_id:
            raise ValueError("starting cash unavailable: no capital pool id")
        try:
            if self._capital_pool_reader is not None:
                pool = self._capital_pool_reader(pool_id)
            if not isinstance(pool, Mapping):
                pool = read_capital_pool_record(pool_id)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"starting cash unavailable: capital pool {pool_id} read failed: {exc}") from exc
        if not isinstance(pool, Mapping):
            raise ValueError(f"starting cash unavailable: capital pool {pool_id} not readable")
        budget = pool.get("budget")
        if isinstance(budget, bool) or not isinstance(budget, (int, float, str)):
            raise ValueError(f"starting cash unavailable: capital pool {pool_id} has no budget")
        budget_value = _finite_float(budget, field="capital pool budget", positive=True)
        if self._fill_count != 0:
            raise ValueError("starting cash unavailable: ledger has fills but no recorded starting cash")
        self._initial_cash = budget_value
        self._cash = budget_value
        self._starting_cash_resolved = True
        self._starting_cash_error = None
        # Record the starting cash now so a later budget change cannot rewrite it.
        self._persist_state()

    def resolve_starting_cash(self) -> bool:
        """Non-raising form of ``_ensure_starting_cash``; the reason stays readable."""
        try:
            self._ensure_starting_cash()
        except Exception as exc:  # noqa: BLE001
            self._starting_cash_error = str(exc)
            return False
        return True

    @property
    def starting_cash_error(self) -> str | None:
        return self._starting_cash_error

    @staticmethod
    def _parse_strict_iso_date(raw: Any) -> Any:
        if raw is None or isinstance(raw, bool):
            return None
        if hasattr(raw, "year") and hasattr(raw, "month") and hasattr(raw, "day") and not isinstance(raw, datetime):
            return raw
        text = str(raw).strip()
        if len(text) < 10:
            return None
        date_part = text[:10]
        if len(text) > 10 and text[10] not in ("T", " "):
            return None
        try:
            return datetime.fromisoformat(date_part).date()
        except ValueError:
            return None

    @staticmethod
    def _validated_drawdown_ladder(raw: Any) -> dict[str, Any] | None:
        if raw is None:
            return None
        if not isinstance(raw, dict) or raw.get("state") not in LADDER_STATES:
            raise ValueError("paper performance ledger drawdown_ladder is invalid")
        out: dict[str, Any] = {"state": raw["state"]}
        for key in ("peak", "trigger_peak"):
            value = raw.get(key)
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                    raise ValueError(f"paper performance ledger drawdown_ladder.{key} is invalid")
                value = float(value)
            out[key] = value
        for key in ("policy_key", "as_of", "last_event_day"):
            value = raw.get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"paper performance ledger drawdown_ladder.{key} is invalid")
            out[key] = value
        return out

    def drawdown_ladder_state(self) -> dict[str, Any] | None:
        return dict(self._drawdown_ladder) if self._drawdown_ladder is not None else None

    def advance_drawdown_ladder(
        self, *, policy: RiskPolicy, equity: float | None, as_of: str | None = None,
    ) -> dict[str, Any] | None:
        """Step the deterministic pool drawdown ladder with the pool's equity; persist when it changes.

        None when the bound policy carries no valid warn/risk_off pair (nothing is invented) or equity is unknown.
        A transition is logged once; at most one transition event per trading day is emitted (further flips on the
        same day change the state but do not emit).
        """
        thresholds = drawdown_ladder_thresholds(policy)
        if thresholds is None or equity is None or not math.isfinite(float(equity)) or float(equity) <= 0:
            return None
        stamp = as_of or _iso_now()
        previous = self._drawdown_ladder
        seed = float(self._initial_cash) if self._starting_cash_resolved and self._initial_cash else None
        new_state, transition = drawdown_ladder_step(
            previous, equity=float(equity), thresholds=thresholds,
            policy_key=drawdown_ladder_policy_key(policy), as_of=stamp, seed_peak=seed,
        )
        new_state["last_event_day"] = (previous or {}).get("last_event_day")
        if transition is not None:
            day = stamp[:10]
            if new_state["last_event_day"] != day:
                new_state["last_event_day"] = day
                log.warning(
                    "pool_drawdown_ladder_transition pool=%s from=%s to=%s drawdown_pct=%.6g warn=%s risk_off=%s peak=%s as_of=%s",
                    self._capital_pool_id, transition["from"], transition["to"], transition["drawdown_pct"],
                    thresholds[0], thresholds[1], transition["peak"], stamp,
                )
        comparable = ("state", "peak", "trigger_peak", "policy_key", "last_event_day")
        if previous is None or any(previous.get(k) != new_state.get(k) for k in comparable):
            self._drawdown_ladder = new_state
            self._persist_state()
        else:
            self._drawdown_ladder = {**previous, "as_of": stamp}
        return dict(self._drawdown_ladder)

    def EvaluateOrderRiskGate(self, **kwargs: Any) -> dict[str, Any]:  # noqa: N802
        """Pre-trade order risk gate; adds the paper pool drawdown ladder reasons (see ``_evaluate_order_risk_gate``)."""
        self._gate_ladder_note = None
        result = self._evaluate_order_risk_gate(**kwargs)
        note, self._gate_ladder_note = self._gate_ladder_note, None
        if not isinstance(result, dict) or not note:
            return result
        result["drawdown_ladder"] = dict(note)
        if note["state"] != LADDER_HALVED or not note.get("is_opening"):
            return result
        evidence = result.get("sizing_evidence")
        binding = evidence.get("binding_limit") if isinstance(evidence, dict) else None
        halved_bound = binding in ("gross_limit", "max_leverage") or result.get("reason") in (
            "gross_limit", "leverage_limit", "gross_exposure_limit_exceeded", "leverage_limit_exceeded")
        if not halved_bound:
            return result
        if isinstance(evidence, dict):
            evidence["halved_binding_limit"] = binding
            evidence["binding_limit"] = "drawdown_halved_budget"
            result["binding_limit"] = "drawdown_halved_budget"
        if not result.get("accepted") and int((evidence or {}).get("permitted_units") or 0) <= 0:
            result["reason"] = "drawdown_halved_budget_exhausted"
        return result

    def _evaluate_order_risk_gate(  # noqa: N802
        self,
        *,
        symbol: str,
        side: str,
        quantity: float,
        price: float | None,
        instrument_id: str,
        kind: str = "cash_share",
        multiplier: float = 1.0,
        contract: str | None = None,
        contract_month: str | None = None,
        price_basis: str | None = None,
        price_source: str | None = None,
        price_as_of: str | None = None,
        persona_binding_id: str | None = None,
        signal_id: str | None = None,
        reservation_id: str | None = None,
        is_market: bool = True,
    ) -> dict[str, Any]:
        """Evaluate the pre-trade order-level risk gate without mutating the ledger."""
        binding_id = self._resolve_persona_binding_id(persona_binding_id)
        norm_u = self._normalise_underlying_symbol(
            symbol, self._current_signal_metadata
        )
        clean_kind = str(kind or "cash_share").strip().lower() or "cash_share"
        signed_order_qty = float(quantity) if str(side).lower() == "buy" else -float(quantity)
        key = (binding_id, norm_u, instrument_id)
        existing_pos = self._instrument_positions.get(key)
        q_before = float(existing_pos.get("quantity", 0.0)) if existing_pos else 0.0
        if clean_kind == "cash_share" and existing_pos is None:
            try:
                native, exchange = normalize_taiwan_symbol(symbol)
                q_before = self._taiwan_underlying_holding_quantity(native, exchange)
            except Exception:
                q_before = float(self._holding(symbol).Quantity)
        if clean_kind == "cash_share" and abs(q_before) > 1e-12:
            # Order quantity is in its trade session's units; so must q_before be.
            q_before, _post = self._holding_in_fill_units(
                symbol, q_before, is_market=is_market,
                price_as_of=price_as_of if is_market else None,
            )
        q_after = q_before + signed_order_qty
        is_sign_reversal = (
            abs(q_before) > 1e-12
            and abs(q_after) > 1e-12
            and ((q_before > 0 and q_after < 0) or (q_before < 0 and q_after > 0))
        )
        is_opening_or_increasing = (abs(q_after) > abs(q_before) + 1e-12) or is_sign_reversal

        raw_decision_id = str(
            self._current_signal_metadata.get("decision_id") or ""
        ).strip()
        try:
            self._ensure_starting_cash()
        except Exception as exc:  # noqa: BLE001 - any unreadable budget fails closed
            self._starting_cash_error = str(exc)
            return {
                "accepted": False,
                "risk_status": "rejected",
                "reason": "starting_cash_unavailable",
                "required": "capital_pool_budget",
                "available": str(exc),
                "limit": "positive_capital_pool_budget",
                "instrument_id": instrument_id,
                "decision_id": raw_decision_id or f"rg-{uuid.uuid4()}",
            }
        try:
            policy = self._resolve_active_risk_policy()
        except (RiskPolicyError, RiskPolicyLoadError, OSError, KeyError, ValueError, TypeError) as exc:
            decision_id = raw_decision_id or f"rg-{uuid.uuid4()}"
            return {
                "accepted": False,
                "risk_status": "rejected",
                "reason": "risk_policy_unavailable",
                "required": str(self._configured_risk_policy_id or "bound_pool_risk_policy"),
                "available": str(exc),
                "limit": "valid_active_risk_policy",
                "instrument_id": instrument_id,
                "decision_id": decision_id,
            }
        holidays = self._active_holidays()

        # 1. Check settlement_pending on this underlying
        for (b_id, u_code, _inst_id), pos in self._instrument_positions.items():
            if b_id == binding_id and u_code == norm_u and pos.get("status") == "settlement_pending":
                decision_id = raw_decision_id or f"rg-{uuid.uuid4()}"
                return {
                    "accepted": False,
                    "risk_status": "rejected",
                    "reason": "settlement_pending",
                    "required": 0.0,
                    "available": 0.0,
                    "limit": 0.0,
                    "instrument_id": instrument_id,
                    "decision_id": decision_id,
                }

        # 2. Check margin_call_active (blocks opening/increasing/reversing; allows pure reducing)
        if self._margin_call_active and is_opening_or_increasing:
            snap = self.ledger_reconciliation_snapshot()
            decision_id = raw_decision_id or f"rg-{uuid.uuid4()}"
            return {
                "accepted": False,
                "risk_status": "rejected",
                "reason": "margin_call_active",
                "required": float(snap["maintenance_margin_required"]),
                "available": float(snap["equity"]),
                "limit": float(snap["maintenance_margin_required"]),
                "instrument_id": instrument_id,
                "decision_id": decision_id,
            }

        # 3. Check candidates membership & expiring contract on last_trading_day
        candidates_raw = self._current_signal_metadata.get("candidates")
        if candidates_raw is None:
            candidates_raw = self._current_signal_metadata.get("admitted_candidates")
        if isinstance(candidates_raw, (list, tuple, set, frozenset)):
            admitted_ids: list[str] = []
            for item in candidates_raw:
                if isinstance(item, Mapping):
                    cid = str(item.get("instrument_id") or "").strip()
                    if cid:
                        admitted_ids.append(cid)
                elif isinstance(item, str) and item.strip():
                    admitted_ids.append(item.strip())
            if instrument_id not in admitted_ids:
                decision_id = raw_decision_id or f"rg-{uuid.uuid4()}"
                return {
                    "accepted": False,
                    "risk_status": "rejected",
                    "reason": "instrument_not_in_candidates",
                    "required": instrument_id,
                    "available": admitted_ids,
                    "limit": admitted_ids,
                    "instrument_id": instrument_id,
                    "decision_id": decision_id,
                }

        # ``trade_date`` is the D-1 settlement session on a signal carrying open
        # futures; the entry gate needs the decision day, which stays in
        # ``as_of_trading_day``.
        trade_date_raw = (
            self._current_signal_metadata.get("as_of_trading_day")
            or self._current_signal_metadata.get("trade_date")
            or self._current_signal_metadata.get("as_of_date")
            or self._current_signal_metadata.get("signal_date")
        )
        parsed_trade_date = self._parse_strict_iso_date(trade_date_raw)

        if clean_kind == "stock_future" and contract_month and parsed_trade_date is not None:
            try:
                ltd = last_trading_day(str(contract_month), holidays)
                if is_opening_or_increasing and parsed_trade_date >= ltd:
                    decision_id = raw_decision_id or f"rg-{uuid.uuid4()}"
                    return {
                        "accepted": False,
                        "risk_status": "rejected",
                        "reason": "instrument_not_in_candidates",
                        "required": instrument_id,
                        "available": [],
                        "limit": ltd.isoformat(),
                        "instrument_id": instrument_id,
                        "decision_id": decision_id,
                    }
            except Exception:
                decision_id = raw_decision_id or f"rg-{uuid.uuid4()}"
                return {
                    "accepted": False,
                    "risk_status": "rejected",
                    "reason": "instrument_not_in_candidates",
                    "required": instrument_id,
                    "available": [],
                    "limit": str(contract_month),
                    "instrument_id": instrument_id,
                    "decision_id": decision_id,
                }

        # 4. Check price freshness and futures price basis (strict D-1 settlement requirement)
        if clean_kind == "stock_future":
            src_lower = str(price_source or "").strip().lower()
            basis_lower = str(price_basis or "").strip().lower()
            disallowed_stock_sources = {
                "stock_close",
                "equity_close",
                "twse_close",
                "tpex_close",
                "underlying_close",
            }
            if (
                self._current_signal_metadata.get("price_stale") is True
                or price is None
                or not math.isfinite(float(price))
                or float(price) <= 0
                or basis_lower != "futures_daily_settlement_prev_session"
                or src_lower in disallowed_stock_sources
            ):
                decision_id = raw_decision_id or f"rg-{uuid.uuid4()}"
                return {
                    "accepted": False,
                    "risk_status": "rejected",
                    "reason": "price_stale",
                    "required": "futures_daily_settlement_prev_session",
                    "available": basis_lower or src_lower or "missing",
                    "limit": "futures_daily_settlement_prev_session",
                    "instrument_id": instrument_id,
                    "decision_id": decision_id,
                }
            price_date_raw = (
                self._current_signal_metadata.get("price_date")
                or self._current_signal_metadata.get("settlement_date")
                or price_as_of
            )
            parsed_price_date = self._parse_strict_iso_date(price_date_raw)
            if parsed_trade_date is None or parsed_price_date is None:
                decision_id = raw_decision_id or f"rg-{uuid.uuid4()}"
                return {
                    "accepted": False,
                    "risk_status": "rejected",
                    "reason": "price_stale",
                    "required": "valid_d_minus_1_settlement_and_trade_date",
                    "available": f"trade_date={trade_date_raw!r},price_date={price_date_raw!r}",
                    "limit": "valid_d_minus_1_settlement_and_trade_date",
                    "instrument_id": instrument_id,
                    "decision_id": decision_id,
                }
            expected_prev = previous_trading_day(parsed_trade_date, holidays)
            if parsed_price_date != expected_prev:
                decision_id = raw_decision_id or f"rg-{uuid.uuid4()}"
                return {
                    "accepted": False,
                    "risk_status": "rejected",
                    "reason": "price_stale",
                    "required": expected_prev.isoformat(),
                    "available": parsed_price_date.isoformat(),
                    "limit": expected_prev.isoformat(),
                    "instrument_id": instrument_id,
                    "decision_id": decision_id,
                }

        ref_price = float(price or 0.0)
        current_sig_id = (
            str(
                signal_id
                or reservation_id
                or self._current_signal_metadata.get("signal_id")
                or self._current_signal_metadata.get("reservation_id")
                or ""
            ).strip()
            or None
        )
        active_res = self.active_order_reservations(exclude_id=current_sig_id)
        reserved_cash = sum(float(r.get("cash_reserved") or 0.0) for r in active_res if not r.get("is_risk_reducing"))
        reserved_margin = sum(float(r.get("margin_reserved") or 0.0) for r in active_res if not r.get("is_risk_reducing"))
        reserved_gross = sum(float(r.get("gross_notional") or 0.0) for r in active_res if not r.get("is_risk_reducing"))
        reserved_signed_net = sum(float(r.get("signed_net_notional") or 0.0) for r in active_res if not r.get("is_risk_reducing"))
        reserved_underlying: dict[str, float] = {}
        for r in active_res:
            if r.get("is_risk_reducing"):
                continue
            r_u = str(r.get("underlying") or "").strip()
            if r_u:
                reserved_underlying[r_u] = reserved_underlying.get(r_u, 0.0) + float(r.get("gross_notional") or 0.0)
        scalar_ctx_cash_res = float(
            self._current_signal_metadata.get("cash_reserved")
            or self._current_signal_metadata.get("reserved_cash")
            or 0.0
        )
        if scalar_ctx_cash_res > reserved_cash:
            reserved_cash = scalar_ctx_cash_res

        # 5. Compute pre-order and post-order exposure and margin marked at ref_price
        equity_holdings_before = 0.0
        futures_unrealized_before = 0.0
        gross_notional_before = 0.0
        signed_net_notional_before = 0.0
        margin_reserved_before = 0.0
        underlying_notional_before: dict[str, float] = {}
        underlying_same_dir_before = 0.0

        equity_holdings_after = 0.0
        futures_unrealized_after = 0.0
        gross_notional_after = 0.0
        signed_net_notional_after = 0.0
        margin_reserved_after = 0.0
        underlying_notional_after: dict[str, float] = {}

        seen_target = False
        for pos_key, pos in self._instrument_positions.items():
            # Target position: q_before is in fill-session units, matching ref_price.
            pos_qty_b = q_before if (pos_key == key and ref_price > 0) else float(pos.get("quantity", 0.0))
            pos_mult_b = float(pos.get("multiplier", 1.0))
            pos_mark_b = ref_price if (pos_key == key and ref_price > 0) else float(pos.get("mark_price", 0.0))
            pos_avg_b = float(pos.get("average_entry_price", pos_mark_b))
            pos_kind_b = str(pos.get("kind", "cash_share"))
            pos_contract_b = (contract or pos.get("contract")) if pos_key == key else pos.get("contract")
            pos_u_b = norm_u if pos_key == key else str(pos.get("normalised_underlying", ""))
            pos_meta_b = {**pos, **self._current_signal_metadata} if pos_key == key else pos
            if abs(pos_qty_b) > 1e-12:
                sn_b = pos_qty_b * pos_mult_b * pos_mark_b
                gross_notional_before += abs(sn_b)
                signed_net_notional_before += sn_b
                if pos_u_b:
                    underlying_notional_before[pos_u_b] = underlying_notional_before.get(pos_u_b, 0.0) + abs(sn_b)
                    if pos_u_b == norm_u and ((pos_qty_b > 0 and signed_order_qty > 0) or (pos_qty_b < 0 and signed_order_qty < 0)):
                        underlying_same_dir_before += abs(sn_b)
                if pos_kind_b == "stock_future":
                    futures_unrealized_before += pos_qty_b * pos_mult_b * (pos_mark_b - pos_avg_b)
                    m_info_b = self.compute_futures_margin_per_contract(
                        pos_contract_b,
                        pos_mark_b,
                        multiplier=pos_mult_b,
                        underlying=pos_u_b,
                        metadata=pos_meta_b,
                    )
                    margin_reserved_before += abs(pos_qty_b) * m_info_b["initial_margin_per_contract"]
                else:
                    equity_holdings_before += sn_b

            if pos_key == key:
                seen_target = True
                qty_i = q_after
                mult_i = float(multiplier)
                mark_i = ref_price
                avg_i = float(pos.get("average_entry_price", ref_price))
                if abs(q_before) <= 1e-12:
                    avg_i = ref_price
                elif (q_before > 0 and signed_order_qty > 0) or (q_before < 0 and signed_order_qty < 0):
                    avg_i = (abs(q_before) * avg_i + abs(signed_order_qty) * ref_price) / abs(q_after)
                elif abs(signed_order_qty) > abs(q_before):
                    avg_i = ref_price
                kind_i = clean_kind
                contract_i = contract or pos.get("contract")
                u_i = norm_u
                meta_i = {**pos, **self._current_signal_metadata}
            else:
                qty_i = float(pos.get("quantity", 0.0))
                mult_i = float(pos.get("multiplier", 1.0))
                mark_i = float(pos.get("mark_price", 0.0))
                avg_i = float(pos.get("average_entry_price", mark_i))
                kind_i = str(pos.get("kind", "cash_share"))
                contract_i = pos.get("contract")
                u_i = str(pos.get("normalised_underlying", ""))
                meta_i = pos

            if abs(qty_i) <= 1e-12:
                continue
            signed_notional_i = qty_i * mult_i * mark_i
            gross_notional_after += abs(signed_notional_i)
            signed_net_notional_after += signed_notional_i
            if u_i:
                underlying_notional_after[u_i] = underlying_notional_after.get(u_i, 0.0) + abs(signed_notional_i)
            unreal_i = qty_i * mult_i * (mark_i - avg_i)
            if kind_i == "stock_future":
                futures_unrealized_after += unreal_i
                m_info = self.compute_futures_margin_per_contract(
                    contract_i,
                    mark_i,
                    multiplier=mult_i,
                    underlying=u_i,
                    metadata=meta_i,
                )
                margin_reserved_after += abs(qty_i) * m_info["initial_margin_per_contract"]
            else:
                equity_holdings_after += qty_i * mult_i * mark_i

        if not seen_target and abs(q_before) > 1e-12:
            sn_b_unseen = q_before * float(multiplier) * ref_price
            gross_notional_before += abs(sn_b_unseen)
            signed_net_notional_before += sn_b_unseen
            if norm_u:
                underlying_notional_before[norm_u] = underlying_notional_before.get(norm_u, 0.0) + abs(sn_b_unseen)
                if (q_before > 0 and signed_order_qty > 0) or (q_before < 0 and signed_order_qty < 0):
                    underlying_same_dir_before += abs(sn_b_unseen)
            if clean_kind != "stock_future":
                equity_holdings_before += sn_b_unseen

        if not seen_target and abs(q_after) > 1e-12:
            signed_notional_t = q_after * float(multiplier) * ref_price
            gross_notional_after += abs(signed_notional_t)
            signed_net_notional_after += signed_notional_t
            if norm_u:
                underlying_notional_after[norm_u] = underlying_notional_after.get(norm_u, 0.0) + abs(signed_notional_t)
            if clean_kind == "stock_future":
                m_info = self.compute_futures_margin_per_contract(
                    contract,
                    ref_price,
                    multiplier=multiplier,
                    underlying=norm_u,
                    metadata=self._current_signal_metadata,
                )
                margin_reserved_after += abs(q_after) * m_info["initial_margin_per_contract"]
            else:
                equity_holdings_after += q_after * float(multiplier) * ref_price

        if is_opening_or_increasing and (reserved_gross > 0 or reserved_margin > 0 or reserved_signed_net != 0):
            gross_notional_after += reserved_gross
            signed_net_notional_after += reserved_signed_net
            margin_reserved_after += reserved_margin
            for r_u, r_val in reserved_underlying.items():
                underlying_notional_after[r_u] = underlying_notional_after.get(r_u, 0.0) + r_val

        raw_cash_before = float(self._cash) - float(self._injected_equity_capital)
        effective_cash_before = raw_cash_before - reserved_cash
        equity_before = raw_cash_before + equity_holdings_before + futures_unrealized_before
        unladdered_policy = policy
        ladder_drawdown_pct: float | None = None
        ladder = self.advance_drawdown_ladder(policy=policy, equity=equity_before)
        if ladder is not None:
            ladder_peak = float(ladder.get("peak") or 0.0)
            ladder_drawdown_pct = max(0.0, (ladder_peak - equity_before) / ladder_peak) if ladder_peak > 0 else None
            ladder_thresholds = drawdown_ladder_thresholds(policy)
            self._gate_ladder_note = {
                "state": ladder["state"], "is_opening": bool(is_opening_or_increasing),
                "drawdown_pct": ladder_drawdown_pct, "peak": ladder.get("peak"),
                "warn": ladder_thresholds[0] if ladder_thresholds else None,
                "risk_off": ladder_thresholds[1] if ladder_thresholds else None,
            }
            if is_opening_or_increasing and ladder["state"] == LADDER_REDUCE_ONLY:
                return {
                    "accepted": False,
                    "risk_status": "rejected",
                    "reason": "drawdown_risk_off",
                    "diagnostic": (
                        f"pool drawdown {ladder_drawdown_pct:.6g} from peak {ladder_peak:.6g} reached the risk_off "
                        f"threshold; reduce_only until a new policy version is bound"
                    ),
                    "required": float(ladder_drawdown_pct or 0.0),
                    "available": float(equity_before),
                    "limit": float(ladder_thresholds[1]) if ladder_thresholds else 0.0,
                    "instrument_id": instrument_id,
                    "decision_id": raw_decision_id or f"rg-{uuid.uuid4()}",
                    "risk_policy_id": policy.risk_policy_id,
                    "risk_policy_version": str(policy.version),
                    "risk_policy_digest": risk_policy_digest(policy),
                }
            if is_opening_or_increasing and ladder["state"] == LADDER_HALVED:
                # Halved: the usable gross exposure and leverage are 0.5 x the policy limits for opening or
                # increasing orders (held positions are never force-closed; reducing orders keep the full policy).
                halved: dict[str, Any] = {}
                for limit_name in ("gross_limit", "max_leverage"):
                    configured = getattr(policy, limit_name, None)
                    if configured is not None:
                        halved[limit_name] = float(configured) * LADDER_HALVED_BUDGET_FACTOR
                policy = _dc_replace(policy, **halved)
        min_reserve_pct = getattr(policy, "min_cash_reserve_pct", None)
        min_reserve_abs = getattr(policy, "min_cash_reserve", None)
        cash_reserve_required = max(
            float(min_reserve_pct) * equity_before if (min_reserve_pct is not None and equity_before > 0) else 0.0,
            float(min_reserve_abs) if min_reserve_abs is not None else 0.0,
            0.0,
        )
        free_margin_before = equity_before - margin_reserved_before - reserved_margin - reserved_cash
        spendable_cash_before = max(0.0, min(effective_cash_before, free_margin_before) - cash_reserve_required)

        is_pure_reducing_exit = (
            not is_opening_or_increasing
            and abs(q_before) > 1e-12
            and abs(signed_order_qty) > 1e-12
            and abs(q_after) < abs(q_before) - 1e-12
        )

        # Resolve blueprint limit facts (sector_exposures, turnover, liquidity)
        all_sector_underlyings = set(underlying_notional_before.keys()) | set(underlying_notional_after.keys()) | set(reserved_underlying.keys())
        if norm_u:
            all_sector_underlyings.add(norm_u)
        sector_by_u, missing_sector_underlyings = self._resolve_sector_classifications(
            all_sector_underlyings,
            as_of_trading_day=parsed_trade_date,
        )
        norm_u_sector = sector_by_u.get(norm_u) if norm_u else None
        sector_limit_dec = (
            _sector_limit_for_key(policy.max_sector_exposure, norm_u_sector)
            if (policy.max_sector_exposure not in (None, {}) and norm_u_sector is not None)
            else None
        )
        sector_limit_mult = float(sector_limit_dec) if sector_limit_dec is not None else None
        sector_before_notional = 0.0
        if norm_u_sector is not None:
            for u_k, u_val in underlying_notional_before.items():
                if sector_by_u.get(u_k) == norm_u_sector:
                    sector_before_notional += float(u_val)
            for u_k, r_val in reserved_underlying.items():
                if sector_by_u.get(u_k) == norm_u_sector:
                    sector_before_notional += float(r_val)
        sector_unavailable_for_order = bool(
            policy.max_sector_exposure not in (None, {})
            and (bool(missing_sector_underlyings) or (norm_u and norm_u_sector is None))
        )

        sizing_evidence = self._compute_submission_sizing_evidence(
            symbol=symbol,
            underlying=norm_u,
            instrument_id=instrument_id,
            kind=clean_kind,
            side=side,
            requested_quantity=float(quantity),
            ref_price=ref_price,
            multiplier=float(multiplier),
            contract=contract,
            policy=policy,
            q_before=q_before,
            is_opening_or_increasing=is_opening_or_increasing,
            raw_cash_before=raw_cash_before,
            effective_cash_before=effective_cash_before,
            spendable_cash_before=spendable_cash_before,
            cash_reserve_required=cash_reserve_required,
            reserved_cash=reserved_cash,
            reserved_margin=reserved_margin,
            reserved_gross=reserved_gross,
            equity_before=equity_before,
            gross_before=gross_notional_before + reserved_gross,
            signed_net_before=signed_net_notional_before + reserved_signed_net,
            underlying_before=underlying_notional_before.get(norm_u, 0.0) + reserved_underlying.get(norm_u, 0.0),
            underlying_same_dir_before=underlying_same_dir_before + reserved_underlying.get(norm_u, 0.0),
            sector_before=sector_before_notional,
            sector_limit_mult=sector_limit_mult,
            sector_unavailable=sector_unavailable_for_order,
            margin_reserved_before=margin_reserved_before + reserved_margin,
            active_reservations_count=len(active_res),
            current_sig_id=current_sig_id,
        )
        sizing_evidence["risk_policy_digest"] = risk_policy_digest(unladdered_policy)
        policy_provenance = {
            "risk_policy_id": policy.risk_policy_id,
            "risk_policy_version": str(policy.version),
            "risk_policy_digest": risk_policy_digest(unladdered_policy),
            "permitted_units": sizing_evidence["permitted_units"],
            "binding_limit": sizing_evidence["binding_limit"],
            "sizing_evidence": sizing_evidence,
        }

        # For cash_share orders, cash changes by -signed_order_qty * ref_price, which cancels
        # with the change in equity_holdings_after at ref_price; so equity_after marked at
        # ref_price equals current cash (adjusted for cash_share delta) + equity_holdings_after + futures_unrealized_after.
        cash_after_order = raw_cash_before
        if clean_kind == "cash_share":
            order_commission, order_tax = cash_share_costs(
                symbol, "buy" if signed_order_qty > 0 else "sell", abs(signed_order_qty), ref_price
            )
            cash_after_order -= signed_order_qty * float(multiplier) * ref_price
            cash_after_order -= order_commission + order_tax
            if signed_order_qty > 0 and (cash_after_order - reserved_cash) < -1e-9:
                decision_id = raw_decision_id or f"rg-{uuid.uuid4()}"
                return {
                    "accepted": False,
                    "risk_status": "rejected",
                    "reason": "insufficient_cash",
                    "required": float(buy_cash_required(symbol, signed_order_qty, ref_price)),
                    "available": float(effective_cash_before),
                    "limit": float(effective_cash_before),
                    "instrument_id": instrument_id,
                    "decision_id": decision_id,
                    **policy_provenance,
                }
            if (
                signed_order_qty > 0
                and is_opening_or_increasing
                and cash_reserve_required > 0
                and (cash_after_order - reserved_cash) + 1e-9 < cash_reserve_required
            ):
                decision_id = raw_decision_id or f"rg-{uuid.uuid4()}"
                return {
                    "accepted": False,
                    "risk_status": "rejected",
                    "reason": "cash_reserve",
                    "required": float(buy_cash_required(symbol, signed_order_qty, ref_price) + cash_reserve_required),
                    "available": float(effective_cash_before),
                    "limit": float(spendable_cash_before),
                    "instrument_id": instrument_id,
                    "decision_id": decision_id,
                    **policy_provenance,
                }
        elif existing_pos is not None and abs(q_before) > 1e-12:
            # If reducing/closing/flipping an existing future at ref_price, realized + unrealized
            # at ref_price equals q_before * mult * (ref_price - avg_before)
            avg_before = float(existing_pos.get("average_entry_price", ref_price))
            total_pos_pnl_at_ref = q_before * float(multiplier) * (ref_price - avg_before)
            futures_unrealized_after = (
                futures_unrealized_after
                - (
                    q_after * float(multiplier) * (ref_price - (
                        avg_before
                        if (q_before > 0 and q_after > 0) or (q_before < 0 and q_after < 0)
                        else ref_price
                    ))
                    if abs(q_after) > 1e-12 and not ((q_before > 0 and signed_order_qty > 0) or (q_before < 0 and signed_order_qty < 0))
                    else 0.0
                )
                + (
                    total_pos_pnl_at_ref
                    if not ((q_before > 0 and signed_order_qty > 0) or (q_before < 0 and signed_order_qty < 0))
                    else 0.0
                )
            )
        equity_after = cash_after_order + equity_holdings_after + futures_unrealized_after
        if equity_after > 0:
            gross_mult = gross_notional_after / equity_after
            net_mult = abs(signed_net_notional_after) / equity_after
            leverage_mult = gross_notional_after / equity_after
            target_weights = {
                u_key: val / equity_after for u_key, val in underlying_notional_after.items()
            }
        else:
            gross_mult = float("inf")
            net_mult = float("inf")
            leverage_mult = float("inf")
            target_weights = {u_key: 1e9 for u_key in underlying_notional_after}

        post_order_free_cash = cash_after_order - reserved_cash - (margin_reserved_after if clean_kind == "stock_future" else 0.0)
        observed_cash_reserve_pct = (
            (post_order_free_cash / equity_before)
            if (is_opening_or_increasing and equity_before > 0)
            else None
        )
        observed_cash_reserve = post_order_free_cash if is_opening_or_increasing else None

        # Sector exposures after order
        observed_sector_exposures: dict[str, float] = {}
        eval_metadata: dict[str, Any] = {}
        if sector_unavailable_for_order:
            eval_metadata["missing_sector_symbols"] = missing_sector_underlyings or ([norm_u] if norm_u else ["unknown"])
        else:
            for u_k, val in underlying_notional_after.items():
                if val <= 0:
                    continue
                sec_k = sector_by_u.get(u_k)
                if sec_k:
                    observed_sector_exposures[sec_k] = observed_sector_exposures.get(sec_k, 0.0) + (
                        (val / equity_after) if equity_after > 0 else 1e9
                    )

        # Turnover over policy window (including current order notional)
        order_notional_abs = abs(float(signed_order_qty)) * float(multiplier) * ref_price
        prior_turnover_notional, turnover_fact_unavailable = self._resolve_prior_turnover_notional(
            policy,
            as_of_trading_day=parsed_trade_date,
        )
        if turnover_fact_unavailable or prior_turnover_notional is None:
            observed_turnover: float | None = None
        else:
            total_turnover_notional = float(prior_turnover_notional) + reserved_gross + order_notional_abs
            observed_turnover = (total_turnover_notional / equity_after) if equity_after > 0 else 1e9

        # Liquidity observation (avg_daily_volume and order_pct_adv)
        resolved_adv = self._resolve_order_avg_daily_volume(
            norm_u,
            instrument_id,
            clean_kind,
            as_of_trading_day=parsed_trade_date,
        )
        if resolved_adv is not None and resolved_adv > 0.0:
            order_vol = abs(float(quantity))
            observed_liquidity: dict[str, Any] = {
                "avg_daily_volume": float(resolved_adv),
                "order_volume": float(order_vol),
                "order_pct_adv": float(order_vol) / float(resolved_adv),
            }
        else:
            observed_liquidity = {}

        order_asset_classes = ["future"] if clean_kind == "stock_future" else ["equity"]
        eval_ctx = RiskPolicyEvaluationContext(
            target_type=RiskPolicyTargetType.RUNTIME_ACTION.value,
            target_id=str(
                raw_decision_id
                or self._current_signal_metadata.get("signal_id")
                or instrument_id
            ),
            capital_pool_id=str(
                self._capital_pool_id
                or self._current_signal_metadata.get("capital_pool_id")
                or self._taiwan_capital_pool_id()
            ),
            target_weights=target_weights,
            gross_exposure=gross_mult if math.isfinite(gross_mult) else 1e9,
            net_exposure=net_mult if math.isfinite(net_mult) else 1e9,
            leverage=leverage_mult if math.isfinite(leverage_mult) else 1e9,
            turnover=observed_turnover,
            sector_exposures=observed_sector_exposures,
            liquidity=observed_liquidity,
            cash_reserve_pct=observed_cash_reserve_pct,
            cash_reserve=observed_cash_reserve,
            runtime_action="order_reduce" if is_pure_reducing_exit else "order_increase",
            drawdown_pct=ladder_drawdown_pct,
            asset_classes=order_asset_classes,
            decision_id=raw_decision_id or None,
            instrument_id=instrument_id,
            metadata=eval_metadata,
        )
        evaluation = RiskPolicyEvaluator().evaluate(policy, eval_ctx)
        decision_id = raw_decision_id or evaluation.trace_id or evaluation.target_id

        failed_checks = [chk for chk in evaluation.checks if chk.status == "failed"]
        failed_codes = {chk.code for chk in failed_checks}
        failed_names = {chk.check_name for chk in failed_checks}
        if (
            "asset_class_not_allowed" in failed_codes
            or "forbidden_asset_class" in failed_codes
            or "asset_class" in failed_names
        ):
            return {
                "accepted": False,
                "risk_status": "rejected",
                "reason": "asset_class_not_allowed",
                "required": order_asset_classes,
                "available": list(policy.allowed_asset_classes),
                "limit": list(policy.allowed_asset_classes or policy.forbidden_asset_classes),
                "instrument_id": instrument_id,
                "decision_id": decision_id,
                "evaluation": evaluation.to_dict(),
                **policy_provenance,
            }

        if (
            clean_kind == "stock_future"
            and is_opening_or_increasing
            and margin_reserved_after + reserved_cash + cash_reserve_required > equity_after + 1e-9
        ):
            if cash_reserve_required > 0 and margin_reserved_after + reserved_cash <= equity_after + 1e-9:
                return {
                    "accepted": False,
                    "risk_status": "rejected",
                    "reason": "cash_reserve",
                    "required": float(margin_reserved_after + cash_reserve_required),
                    "available": float(equity_after - reserved_cash),
                    "limit": float(equity_after - reserved_cash - cash_reserve_required),
                    "instrument_id": instrument_id,
                    "decision_id": decision_id,
                    "evaluation": evaluation.to_dict(),
                    **policy_provenance,
                }
            return {
                "accepted": False,
                "risk_status": "rejected",
                "reason": "insufficient_initial_margin",
                "required": float(margin_reserved_after),
                "available": float(equity_after - reserved_cash),
                "limit": float(equity_after - reserved_cash),
                "instrument_id": instrument_id,
                "decision_id": decision_id,
                "evaluation": evaluation.to_dict(),
                **policy_provenance,
            }

        u_notional_before = underlying_notional_before.get(norm_u, 0.0)
        u_notional_after = underlying_notional_after.get(norm_u, 0.0)
        reduces_single_name = (
            is_pure_reducing_exit
            and (u_notional_after < u_notional_before - 1e-9)
            and all(
                underlying_notional_after.get(u_k, 0.0) <= underlying_notional_before.get(u_k, 0.0) + 1e-9
                for u_k in underlying_notional_after
            )
        )
        reduces_gross = is_pure_reducing_exit and (gross_notional_after < gross_notional_before - 1e-9)
        reduces_leverage = is_pure_reducing_exit and (gross_notional_after < gross_notional_before - 1e-9)
        reduces_net = is_pure_reducing_exit and (
            abs(signed_net_notional_after) < abs(signed_net_notional_before) - 1e-9
        )

        def _is_excused_reducing_check(chk: Any) -> bool:
            if not is_pure_reducing_exit:
                return False
            if chk.check_name == "max_single_name_weight" or chk.code in {
                "pool_risk_policy",
                "max_single_name_weight_limit_exceeded",
            }:
                return reduces_single_name
            if chk.check_name == "gross_exposure" or chk.code == "gross_exposure_limit_exceeded":
                return reduces_gross
            if chk.check_name == "leverage" or chk.code == "leverage_limit_exceeded":
                return reduces_leverage
            if chk.check_name == "net_exposure" or chk.code == "net_exposure_limit_exceeded":
                return reduces_net
            if chk.check_name in {"sector_exposure", "turnover", "liquidity"} or chk.code in {
                "sector_exposure_limit_exceeded",
                "sector_exposures_unavailable",
                "turnover_limit_exceeded",
                "turnover_unavailable",
                "liquidity_min_adv_breach",
                "liquidity_order_pct_adv_breach",
                "liquidity_unavailable",
            }:
                return True
            return False

        unexcused_failed_checks = [chk for chk in failed_checks if not _is_excused_reducing_check(chk)]

        if evaluation.rejected and unexcused_failed_checks:
            max_single_w = max(target_weights.values(), default=0.0)
            max_sector_w = max(observed_sector_exposures.values(), default=0.0)
            default_sector_lim = (
                float(sector_limit_mult)
                if sector_limit_mult is not None
                else (
                    min(float(v) for v in policy.max_sector_exposure.values())
                    if isinstance(policy.max_sector_exposure, Mapping) and policy.max_sector_exposure
                    else (
                        float(policy.max_sector_exposure)
                        if isinstance(policy.max_sector_exposure, (int, float))
                        else 0.0
                    )
                )
            )
            order_weight_req = (order_notional_abs / equity_after) if equity_after > 0 else 0.0
            code_to_reason: dict[str, tuple[str, float, float, float]] = {
                "pool_risk_policy": (
                    "single_name_limit",
                    float(max_single_w),
                    float(equity_after),
                    float(policy.max_single_name_weight) if policy.max_single_name_weight is not None else 0.0,
                ),
                "max_single_name_weight_limit_exceeded": (
                    "single_name_limit",
                    float(max_single_w),
                    float(equity_after),
                    float(policy.max_single_name_weight) if policy.max_single_name_weight is not None else 0.0,
                ),
                "sector_exposure_limit_exceeded": (
                    "max_sector_exposure",
                    float(max_sector_w),
                    float(equity_after),
                    float(default_sector_lim),
                ),
                "sector_exposures_unavailable": (
                    "sector_exposures_unavailable",
                    float(order_weight_req),
                    float(equity_after),
                    float(default_sector_lim),
                ),
                "turnover_limit_exceeded": (
                    "turnover_limit",
                    float(observed_turnover if observed_turnover is not None else order_weight_req),
                    float(equity_after),
                    float(policy.turnover_limit) if policy.turnover_limit is not None else 0.0,
                ),
                "turnover_unavailable": (
                    "turnover_unavailable",
                    float(order_weight_req),
                    float(equity_after),
                    float(policy.turnover_limit) if policy.turnover_limit is not None else 0.0,
                ),
                "liquidity_order_pct_adv_breach": (
                    "liquidity_order_pct_adv_breach",
                    float(observed_liquidity.get("order_pct_adv") or 0.0),
                    float(observed_liquidity.get("avg_daily_volume") or 0.0),
                    float((policy.liquidity_constraints or {}).get("max_order_pct_adv") or 0.0),
                ),
                "liquidity_min_adv_breach": (
                    "liquidity_min_adv_breach",
                    float((policy.liquidity_constraints or {}).get("min_avg_daily_volume") or 0.0),
                    float(observed_liquidity.get("avg_daily_volume") or 0.0),
                    float((policy.liquidity_constraints or {}).get("min_avg_daily_volume") or 0.0),
                ),
                "liquidity_unavailable": (
                    "liquidity_unavailable",
                    float(abs(quantity)),
                    0.0,
                    float(
                        (policy.liquidity_constraints or {}).get("max_order_pct_adv")
                        or (policy.liquidity_constraints or {}).get("min_avg_daily_volume")
                        or 0.0
                    ),
                ),
                "leverage_limit_exceeded": (
                    "leverage_limit",
                    float(leverage_mult),
                    float(equity_after),
                    float(policy.max_leverage) if policy.max_leverage is not None else 0.0,
                ),
                "gross_exposure_limit_exceeded": (
                    "gross_limit",
                    float(gross_mult),
                    float(equity_after),
                    float(policy.gross_limit) if policy.gross_limit is not None else 0.0,
                ),
                "net_exposure_limit_exceeded": (
                    "net_limit",
                    float(net_mult),
                    float(equity_after),
                    float(policy.net_limit) if policy.net_limit is not None else 0.0,
                ),
                "cash_reserve_breach": (
                    "cash_reserve",
                    float(cash_reserve_required),
                    float(equity_after),
                    float(spendable_cash_before),
                ),
            }
            for chk in unexcused_failed_checks:
                if chk.check_name == "max_single_name_weight" or chk.code in code_to_reason:
                    reason_code, req_val, avail_val, lim_val = code_to_reason.get(
                        chk.code,
                        (
                            "single_name_limit",
                            float(max_single_w),
                            float(equity_after),
                            float(policy.max_single_name_weight or 0.0),
                        ),
                    )
                    if chk.code == "sector_exposure_limit_exceeded":
                        if isinstance(chk.observed, Mapping) and chk.observed:
                            req_val = float(next(iter(chk.observed.values())))
                        if isinstance(chk.limit, Mapping) and chk.limit:
                            lim_val = float(next(iter(chk.limit.values())))
                    return {
                        "accepted": False,
                        "risk_status": "rejected",
                        "reason": reason_code,
                        "diagnostic": chk.reason,
                        "required": req_val,
                        "available": avail_val,
                        "limit": lim_val,
                        "instrument_id": instrument_id,
                        "decision_id": decision_id,
                        "evaluation": evaluation.to_dict(),
                        **policy_provenance,
                    }
            return {
                "accepted": False,
                "risk_status": "rejected",
                "reason": "leverage_limit",
                "required": float(leverage_mult),
                "available": float(equity_after),
                "limit": float(policy.max_leverage or 0.0),
                "instrument_id": instrument_id,
                "decision_id": decision_id,
                "evaluation": evaluation.to_dict(),
                **policy_provenance,
            }

        return {
            "accepted": True,
            "risk_status": "succeeded",
            "reason": None,
            "required": float(margin_reserved_after if clean_kind == "stock_future" else gross_mult),
            "available": float(equity_after),
            "limit": float(policy.max_leverage or policy.gross_limit or 0.0),
            "instrument_id": instrument_id,
            "decision_id": decision_id,
            "evaluation": evaluation.to_dict(),
            "risk_reducing_exit_preserved": bool(evaluation.rejected and not unexcused_failed_checks),
            **policy_provenance,
        }

    def _resolve_pool_record_for_facts(self) -> Mapping[str, Any]:
        pool_id = str(
            self._capital_pool_id
            or self._current_signal_metadata.get("capital_pool_id")
            or self._taiwan_capital_pool_id()
            or ""
        ).strip()
        if self._capital_pool_reader is not None and pool_id:
            try:
                rec = self._capital_pool_reader(pool_id)
                if isinstance(rec, Mapping):
                    return rec
            except Exception:
                pass
        if pool_id:
            try:
                rec = read_capital_pool_record(pool_id)
                if isinstance(rec, Mapping):
                    return rec
            except Exception:
                pass
        return {}

    def _resolve_sector_classifications(
        self,
        underlyings: Iterable[str],
        *,
        as_of_trading_day: Any = None,
    ) -> tuple[dict[str, str], list[str]]:
        if self._current_signal_metadata.get("sector_exposures_unavailable") is True:
            return {}, [str(u).strip() for u in sorted(set(underlyings)) if str(u).strip()]
        sector_by_u: dict[str, str] = {}
        raw_root = (
            self._current_signal_metadata.get("normalized_root")
            or os.getenv("PANTHEON_TAIFEX_SSF_NORMALIZED_ROOT")
            or ""
        )
        root_str = str(raw_root).strip()
        if root_str:
            disk_map = read_industry_classifications(root_str, as_of_trading_day=as_of_trading_day)
            if isinstance(disk_map, Mapping):
                for k, v in disk_map.items():
                    if v not in (None, ""):
                        sector_by_u[str(k)] = str(v).strip()

        pool_rec = self._resolve_pool_record_for_facts()
        pool_meta = pool_rec.get("metadata") if isinstance(pool_rec.get("metadata"), Mapping) else {}
        replay_in = (
            self._current_signal_metadata.get("expression_replay_input")
            if isinstance(self._current_signal_metadata.get("expression_replay_input"), Mapping)
            else {}
        )
        replay_budget = replay_in.get("risk_budget") if isinstance(replay_in.get("risk_budget"), Mapping) else {}
        for src in (
            pool_meta.get("sector_by_underlying"),
            pool_rec.get("sector_by_underlying"),
            replay_budget.get("sector_by_underlying"),
            self._current_signal_metadata.get("sector_by_underlying"),
        ):
            if isinstance(src, Mapping):
                for raw_u, raw_sec in src.items():
                    if raw_sec in (None, ""):
                        continue
                    try:
                        u_code = normalize_underlying_code(str(raw_u))
                    except Exception:
                        u_code = str(raw_u).strip()
                    if u_code:
                        sector_by_u[u_code] = str(raw_sec).strip()

        for (_b_id, u_code, _inst_id), pos in self._instrument_positions.items():
            raw_sec = pos.get("sector") or pos.get("industry_code")
            if raw_sec not in (None, "") and u_code and u_code not in sector_by_u:
                sector_by_u[u_code] = str(raw_sec).strip()

        direct_sec = self._current_signal_metadata.get("sector") or self._current_signal_metadata.get("industry_code")
        if direct_sec not in (None, ""):
            raw_u = self._current_signal_metadata.get("underlying") or self._current_signal_metadata.get("symbol")
            if raw_u:
                try:
                    u_code = normalize_underlying_code(str(raw_u))
                except Exception:
                    u_code = str(raw_u).strip()
                if u_code:
                    sector_by_u[u_code] = str(direct_sec).strip()

        missing = [str(u).strip() for u in sorted(set(underlyings)) if str(u).strip() and str(u).strip() not in sector_by_u]
        return sector_by_u, missing

    def _resolve_prior_turnover_notional(
        self,
        policy: RiskPolicy,
        *,
        as_of_trading_day: Any = None,
    ) -> tuple[float | None, bool]:
        if self._current_signal_metadata.get("turnover_unavailable") is True:
            return None, True
        for key in ("turnover_notional", "traded_notional", "rolling_turnover_notional", "turnover_used_notional"):
            raw = self._current_signal_metadata.get(key)
            if raw is not None and not isinstance(raw, bool):
                try:
                    val = float(raw)
                    if math.isfinite(val) and val >= 0.0:
                        return val, False
                except (TypeError, ValueError):
                    pass
        replay_in = (
            self._current_signal_metadata.get("expression_replay_input")
            if isinstance(self._current_signal_metadata.get("expression_replay_input"), Mapping)
            else {}
        )
        replay_budget = replay_in.get("risk_budget") if isinstance(replay_in.get("risk_budget"), Mapping) else {}
        if replay_budget.get("turnover_used_notional") is not None:
            try:
                val = float(replay_budget["turnover_used_notional"])
                if math.isfinite(val) and val >= 0.0:
                    return val, False
            except (TypeError, ValueError):
                pass

        window_days = 1
        if isinstance(policy.metadata, Mapping) and policy.metadata.get("turnover_window_days") is not None:
            try:
                w = int(float(policy.metadata["turnover_window_days"]))
                if w >= 1:
                    window_days = w
            except (TypeError, ValueError):
                pass
        ref_day = _optional_date(as_of_trading_day)

        fill_records: list[Mapping[str, Any]] = []
        meta_fills = self._current_signal_metadata.get("fills") or self._current_signal_metadata.get("virtual_book_fills")
        if isinstance(meta_fills, list):
            fill_records.extend(f for f in meta_fills if isinstance(f, Mapping))
        elif self._ledger_fill_history:
            fill_records.extend(self._ledger_fill_history)
        elif self._member_virtual_books is not None:
            try:
                books = getattr(self._member_virtual_books, "_load", lambda: {})()
                if isinstance(books, Mapping):
                    for b in books.values():
                        if isinstance(b, Mapping) and isinstance(b.get("fills"), list):
                            fill_records.extend(f for f in b["fills"] if isinstance(f, Mapping))
            except Exception:
                pass

        if fill_records:
            total = 0.0
            for item in fill_records:
                if ref_day is not None:
                    raw_ts = item.get("trade_date") or item.get("filled_at") or item.get("timestamp")
                    f_day = _optional_date(str(raw_ts)[:10]) if raw_ts else None
                    if f_day is not None and (ref_day - f_day).days >= window_days:
                        continue
                raw_n = item.get("notional") if item.get("notional") is not None else item.get("gross_notional")
                if raw_n is not None and not isinstance(raw_n, bool):
                    try:
                        total += max(0.0, float(raw_n))
                        continue
                    except (TypeError, ValueError):
                        pass
                try:
                    q = abs(float(item.get("quantity") if item.get("quantity") is not None else (item.get("units") or 0.0)))
                    m = float(item.get("multiplier") if item.get("multiplier") is not None else (item.get("unit") or 1.0))
                    p = float(item.get("fill_price") if item.get("fill_price") is not None else (item.get("price") or 0.0))
                    total += max(0.0, q * m * p)
                except (TypeError, ValueError):
                    pass
            return round(total, 6), False

        if self._fill_count == 0:
            return 0.0, False
        return None, bool(policy.turnover_limit is not None)

    def _resolve_order_avg_daily_volume(
        self,
        underlying: str,
        instrument_id: str,
        kind: str,
        *,
        as_of_trading_day: Any = None,
    ) -> float | None:
        if self._current_signal_metadata.get("liquidity_unavailable") is True:
            return None
        for direct in (
            self._current_signal_metadata.get("avg_daily_volume"),
            (self._current_signal_metadata.get("liquidity") or {}).get("avg_daily_volume")
            if isinstance(self._current_signal_metadata.get("liquidity"), Mapping)
            else None,
        ):
            if direct is not None and not isinstance(direct, bool):
                try:
                    val = float(direct)
                    if math.isfinite(val) and val > 0.0:
                        return val
                except (TypeError, ValueError):
                    pass

        raw_cands = self._current_signal_metadata.get("candidates") or self._current_signal_metadata.get("admitted_candidates")
        if isinstance(raw_cands, (list, tuple)):
            for cand in raw_cands:
                if not isinstance(cand, Mapping):
                    continue
                if str(cand.get("instrument_id") or "").strip() == instrument_id:
                    c_liq = cand.get("liquidity")
                    if isinstance(c_liq, Mapping):
                        raw_v = c_liq.get("avg_daily_volume")
                        if raw_v is None and kind == "stock_future":
                            raw_v = c_liq.get("volume")
                        if raw_v is not None and not isinstance(raw_v, bool):
                            try:
                                val = float(raw_v)
                                if math.isfinite(val) and val > 0.0:
                                    return val
                            except (TypeError, ValueError):
                                pass

        pool_rec = self._resolve_pool_record_for_facts()
        pool_meta = pool_rec.get("metadata") if isinstance(pool_rec.get("metadata"), Mapping) else {}
        replay_in = (
            self._current_signal_metadata.get("expression_replay_input")
            if isinstance(self._current_signal_metadata.get("expression_replay_input"), Mapping)
            else {}
        )
        replay_budget = replay_in.get("risk_budget") if isinstance(replay_in.get("risk_budget"), Mapping) else {}
        for adv_map in (
            self._current_signal_metadata.get("avg_daily_volume_by_underlying"),
            replay_budget.get("avg_daily_volume_by_underlying"),
            pool_rec.get("avg_daily_volume_by_underlying"),
            pool_meta.get("avg_daily_volume_by_underlying"),
        ):
            if isinstance(adv_map, Mapping) and underlying in adv_map and adv_map[underlying] is not None:
                try:
                    val = float(adv_map[underlying])
                    if math.isfinite(val) and val > 0.0:
                        return val
                except (TypeError, ValueError):
                    pass

        raw_root = (
            self._current_signal_metadata.get("normalized_root")
            or os.getenv("PANTHEON_TAIFEX_SSF_NORMALIZED_ROOT")
            or ""
        )
        root_str = str(raw_root).strip()
        if root_str and underlying:
            adv_disk = read_avg_daily_volume(root_str, underlying, as_of_trading_day=as_of_trading_day)
            if adv_disk is not None and adv_disk > 0.0:
                return float(adv_disk)
        return None

    def _compute_submission_sizing_evidence(
        self,
        *,
        symbol: str,
        underlying: str,
        instrument_id: str,
        kind: str,
        side: str,
        requested_quantity: float,
        ref_price: float,
        multiplier: float,
        contract: str | None,
        policy: RiskPolicy,
        q_before: float,
        is_opening_or_increasing: bool,
        raw_cash_before: float,
        effective_cash_before: float,
        spendable_cash_before: float,
        cash_reserve_required: float,
        reserved_cash: float,
        reserved_margin: float,
        reserved_gross: float = 0.0,
        equity_before: float,
        gross_before: float,
        signed_net_before: float,
        underlying_before: float,
        underlying_same_dir_before: float,
        sector_before: float = 0.0,
        sector_limit_mult: float | None = None,
        sector_unavailable: bool = False,
        margin_reserved_before: float,
        active_reservations_count: int,
        current_sig_id: str | None = None,
    ) -> dict[str, Any]:
        """Compute maximum permitted units and binding constraint at submission time."""
        clean_side = str(side or "buy").strip().lower()
        req_units = max(int(round(abs(requested_quantity))), 0)
        per_unit = float(ref_price) * float(multiplier)
        pol_digest = risk_policy_digest(policy)

        if not is_opening_or_increasing:
            clean_sig = (
                str(current_sig_id or self._current_signal_metadata.get("signal_id") or "").strip() or None
            )
            reserved_close = self._reserved_close_quantity_for(
                instrument_id, underlying, side=clean_side, exclude_id=clean_sig
            )
            removable = max(int(round(abs(q_before) - reserved_close)), 0)
            permitted = min(req_units, removable)
            binding = (
                "existing_holding_close_leg"
                if permitted == req_units and permitted > 0
                else ("position_already_closed" if removable == 0 else "available_holding_quantity")
            )
            order_notional = permitted * per_unit
            after_u = max(0.0, underlying_before - order_notional)
            conc = round(after_u / equity_before, 6) if equity_before > 0 else 0.0
            return {
                "risk_policy_id": policy.risk_policy_id,
                "risk_policy_version": str(policy.version),
                "risk_policy_digest": pol_digest,
                "instrument_id": instrument_id,
                "underlying": underlying,
                "side": clean_side,
                "dated_price": ref_price,
                "capital": round(equity_before, 6),
                "available_cash_before": round(raw_cash_before, 6),
                "available_buying_power": round(spendable_cash_before, 6),
                "cash_reserve_required": round(cash_reserve_required, 6),
                "cash_reserved": round(reserved_cash, 6),
                "requested_units": req_units,
                "permitted_units": permitted,
                "binding_limit": binding,
                "order_notional": round(order_notional, 6),
                "fee_inclusive_required_cash": 0.0,
                "requested_fee_inclusive_cash": 0.0,
                "remaining_cash": round(max(0.0, effective_cash_before), 6),
                "after_trade_concentration": conc,
                "after_trade_concentration_of_initial_capital": conc,
                "reservations_applied": active_reservations_count,
                "is_risk_reducing": True,
                "constraint_unit_caps": {"removable_holdings": removable, "requested_units": req_units},
            }

        if per_unit <= 0 or equity_before <= 0:
            return {
                "risk_policy_id": policy.risk_policy_id,
                "risk_policy_version": str(policy.version),
                "risk_policy_digest": pol_digest,
                "instrument_id": instrument_id,
                "underlying": underlying,
                "side": clean_side,
                "dated_price": ref_price,
                "capital": round(equity_before, 6),
                "available_cash_before": round(raw_cash_before, 6),
                "available_buying_power": round(spendable_cash_before, 6),
                "cash_reserve_required": round(cash_reserve_required, 6),
                "cash_reserved": round(reserved_cash, 6),
                "requested_units": req_units,
                "permitted_units": 0,
                "binding_limit": "price_unavailable" if per_unit <= 0 else "non_positive_equity",
                "order_notional": 0.0,
                "fee_inclusive_required_cash": 0.0,
                "requested_fee_inclusive_cash": 0.0,
                "remaining_cash": round(max(0.0, effective_cash_before), 6),
                "after_trade_concentration": 0.0,
                "after_trade_concentration_of_initial_capital": 0.0,
                "reservations_applied": active_reservations_count,
                "is_risk_reducing": False,
                "constraint_unit_caps": {},
            }

        def _order_fee(u: int) -> float:
            if u <= 0:
                return 0.0
            if kind == "cash_share":
                c, t = cash_share_costs(symbol, clean_side, u, ref_price)
                return float(c + t)
            return 0.0

        def _max_units_for_multiple(limit_mult: float | None, used_before: float, *, directional_net: bool = False) -> int | None:
            if limit_mult is None:
                return None
            cap_notional = float(limit_mult) * equity_before
            if directional_net:
                rem = (cap_notional - signed_net_before) if clean_side == "buy" else (cap_notional + signed_net_before)
            else:
                rem = cap_notional - used_before
            if rem <= 0:
                return 0
            u = max(int(rem // per_unit), 0)
            while u > 0:
                eq_after = equity_before - _order_fee(u)
                if eq_after <= 0:
                    u -= 1
                    continue
                if directional_net:
                    after_val = abs(signed_net_before + (u * per_unit if clean_side == "buy" else -u * per_unit))
                else:
                    after_val = used_before + u * per_unit
                if after_val <= float(limit_mult) * eq_after + 1e-9:
                    break
                u -= 1
            return max(u, 0)

        u_gross = _max_units_for_multiple(policy.gross_limit, gross_before)
        u_lev = _max_units_for_multiple(policy.max_leverage, gross_before)
        u_net = _max_units_for_multiple(policy.net_limit, 0.0, directional_net=True)
        u_single = _max_units_for_multiple(policy.max_single_name_weight, underlying_before)
        u_sector: int | None = (
            0
            if sector_unavailable
            else _max_units_for_multiple(sector_limit_mult, sector_before)
        )

        u_cash_after_fees: int | None = None
        u_margin: int | None = None
        if kind == "cash_share" and clean_side == "buy":
            u_c = max(int(spendable_cash_before // per_unit), 0)
            while u_c > 0 and float(buy_cash_required(symbol, u_c, ref_price)) > spendable_cash_before + 1e-9:
                u_c -= 1
            u_cash_after_fees = max(u_c, 0)
        elif kind == "stock_future":
            m_info = self.compute_futures_margin_per_contract(
                contract,
                ref_price,
                multiplier=multiplier,
                underlying=underlying,
                metadata=self._current_signal_metadata,
            )
            m_per = float(m_info["initial_margin_per_contract"])
            avail_for_margin = max(0.0, equity_before - margin_reserved_before - reserved_cash - cash_reserve_required)
            u_margin = max(int(avail_for_margin // m_per), 0) if m_per > 0 else req_units

        # Check target notional / holdings change when expression/pre_trade_sizing metadata is present
        pre_sizing = (
            self._current_signal_metadata.get("pre_trade_sizing")
            if isinstance(self._current_signal_metadata.get("pre_trade_sizing"), Mapping)
            else {}
        )
        exp_dec = (
            self._current_signal_metadata.get("expression_decision")
            if isinstance(self._current_signal_metadata.get("expression_decision"), Mapping)
            else {}
        )
        replay_in = (
            self._current_signal_metadata.get("expression_replay_input")
            if isinstance(self._current_signal_metadata.get("expression_replay_input"), Mapping)
            else {}
        )
        replay_params = replay_in.get("parameters") if isinstance(replay_in.get("parameters"), Mapping) else {}
        allow_pyramiding = bool(
            self._current_signal_metadata.get("allow_pyramiding")
            if self._current_signal_metadata.get("allow_pyramiding") is not None
            else replay_params.get("allow_pyramiding", False)
        )
        raw_target_notional = (
            self._current_signal_metadata.get("target_notional")
            if self._current_signal_metadata.get("target_notional") is not None
            else (
                pre_sizing.get("target_notional")
                if pre_sizing.get("target_notional") is not None
                else exp_dec.get("target_notional")
            )
        )
        pre_existing_u = float(pre_sizing.get("existing_underlying_exposure") or 0.0)
        holdings_increased_since_pretrade = underlying_same_dir_before > pre_existing_u + 1e-6
        u_target_cap: int | None = None
        already_at_target = False
        if raw_target_notional is not None and float(raw_target_notional) > 0:
            t_val = float(raw_target_notional)
            if underlying_same_dir_before >= t_val - 1e-6:
                already_at_target = True
                u_target_cap = 0
            else:
                rem_t = max(0.0, t_val - underlying_same_dir_before)
                u_target_cap = max(int(rem_t // per_unit), 0)
                if u_target_cap == 0:
                    already_at_target = True

        active_caps = [
            u
            for u in (req_units, u_target_cap, u_gross, u_lev, u_net, u_single, u_sector, u_cash_after_fees, u_margin)
            if u is not None
        ]
        permitted = min(active_caps) if active_caps else 0
        any_risk_or_cash_zero = any(
            u is not None and u == 0
            for u in (u_single, u_sector, u_cash_after_fees, u_margin, u_lev, u_net, u_gross)
        )

        # Determine binding limit at submission
        # A satisfied buy target requires no order, even if price drift has also
        # exhausted a risk budget. Preserve the existing priority for sells and
        # for below-target buys whose remainder cannot buy a whole unit.
        buy_target_reached = (
            clean_side == "buy"
            and raw_target_notional is not None
            and float(raw_target_notional) > 0
            and underlying_same_dir_before >= float(raw_target_notional) - 1e-6
        )
        if already_at_target and (buy_target_reached or not any_risk_or_cash_zero):
            binding_limit = "already_at_target"
        else:
            candidates_binding: list[tuple[int, int, str]] = []
            if sector_unavailable and permitted == 0:
                candidates_binding.append((0, -2, "sector_exposures_unavailable"))
            elif u_sector is not None and permitted == u_sector and (u_sector < req_units or permitted == 0):
                sec_prio = -1 if (u_single is None or u_sector < u_single) else 0
                candidates_binding.append((u_sector, sec_prio, "max_sector_exposure"))
            if u_single is not None and permitted == u_single and (u_single < req_units or permitted == 0):
                candidates_binding.append((u_single, 0, "max_single_name_weight"))
            if u_cash_after_fees is not None and permitted == u_cash_after_fees and (u_cash_after_fees < req_units or permitted == 0):
                if cash_reserve_required > 0 and float(buy_cash_required(symbol, max(permitted + 1, 1), ref_price)) <= effective_cash_before + 1e-9:
                    candidates_binding.append((u_cash_after_fees, 1, "cash_reserve"))
                elif reserved_cash > 0 and float(buy_cash_required(symbol, max(permitted + 1, 1), ref_price)) <= (raw_cash_before - cash_reserve_required) + 1e-9:
                    candidates_binding.append((u_cash_after_fees, 2, "competing_reservation"))
                else:
                    candidates_binding.append((u_cash_after_fees, 3, "available_cash_after_fees"))
            if u_margin is not None and permitted == u_margin and (u_margin < req_units or permitted == 0):
                if cash_reserve_required > 0:
                    candidates_binding.append((u_margin, 1, "cash_reserve"))
                elif reserved_cash > 0 or reserved_margin > 0:
                    candidates_binding.append((u_margin, 2, "competing_reservation"))
                else:
                    candidates_binding.append((u_margin, 3, "initial_margin"))
            if u_lev is not None and (u_gross is None or u_lev < u_gross) and permitted == u_lev and (u_lev < req_units or permitted == 0):
                candidates_binding.append((u_lev, 4, "max_leverage"))
            if u_net is not None and (u_gross is None or u_net < u_gross) and permitted == u_net and (u_net < req_units or permitted == 0):
                candidates_binding.append((u_net, 5, "net_limit"))
            if u_gross is not None and permitted == u_gross and (u_gross < req_units or permitted == 0):
                if reserved_gross > 0 and (gross_before - reserved_gross + (permitted + 1) * per_unit) <= float(policy.gross_limit or 0.0) * equity_before:
                    candidates_binding.append((u_gross, 2, "competing_reservation"))
                else:
                    candidates_binding.append((u_gross, 6, "gross_limit"))
            if u_net is not None and permitted == u_net and (u_net < req_units or permitted == 0):
                candidates_binding.append((u_net, 7, "net_limit"))
            if u_lev is not None and permitted == u_lev and (u_lev < req_units or permitted == 0):
                candidates_binding.append((u_lev, 8, "max_leverage"))
            if u_target_cap is not None and permitted == u_target_cap and u_target_cap < req_units:
                target_binding_name = (
                    "existing_holdings_target_notional"
                    if holdings_increased_since_pretrade
                    else "target_notional"
                )
                candidates_binding.append((u_target_cap, 9, target_binding_name))
            if candidates_binding:
                candidates_binding.sort(key=lambda item: (item[0], item[1]))
                binding_limit = candidates_binding[0][2]
            else:
                binding_limit = str(
                    pre_sizing.get("binding_limit")
                    or ("target_notional" if (u_target_cap is not None and permitted == u_target_cap) else "requested_quantity")
                )

        order_notional = permitted * per_unit
        fee_inc_cash = (
            float(buy_cash_required(symbol, permitted, ref_price))
            if (kind == "cash_share" and clean_side == "buy" and permitted > 0 and ref_price > 0)
            else 0.0
        )
        req_fee_inc_cash = (
            float(buy_cash_required(symbol, req_units, ref_price))
            if (kind == "cash_share" and clean_side == "buy" and req_units > 0 and ref_price > 0)
            else 0.0
        )
        fee_amt = max(0.0, fee_inc_cash - order_notional) if (kind == "cash_share" and clean_side == "buy") else 0.0
        rem_cash = max(0.0, effective_cash_before - fee_inc_cash)
        eq_after_perm = max(equity_before - fee_amt, 1e-9)
        after_u_notional = underlying_before + order_notional
        conc_post_fee = round(after_u_notional / eq_after_perm, 6) if eq_after_perm > 0 else 0.0
        conc_initial = round(after_u_notional / equity_before, 6) if equity_before > 0 else 0.0

        return {
            "risk_policy_id": policy.risk_policy_id,
            "risk_policy_version": str(policy.version),
            "risk_policy_digest": pol_digest,
            "instrument_id": instrument_id,
            "underlying": underlying,
            "side": clean_side,
            "dated_price": ref_price,
            "capital": round(equity_before, 6),
            "available_cash_before": round(raw_cash_before, 6),
            "available_buying_power": round(spendable_cash_before, 6),
            "cash_reserve_required": round(cash_reserve_required, 6),
            "cash_reserved": round(reserved_cash, 6),
            "requested_units": req_units,
            "permitted_units": permitted,
            "binding_limit": binding_limit,
            "order_notional": round(order_notional, 6),
            "commission_fee": round(fee_amt, 6),
            "fee_inclusive_required_cash": round(fee_inc_cash, 6),
            "requested_fee_inclusive_cash": round(req_fee_inc_cash, 6),
            "remaining_cash": round(rem_cash, 6),
            "after_trade_underlying_notional": round(after_u_notional, 6),
            "after_trade_concentration": conc_post_fee,
            "after_trade_concentration_of_initial_capital": conc_initial,
            "reservations_applied": active_reservations_count,
            "is_risk_reducing": False,
            "target_notional": float(raw_target_notional) if raw_target_notional is not None else None,
            "existing_same_direction_exposure": round(underlying_same_dir_before, 6),
            "existing_same_direction_weight": round(underlying_same_dir_before / equity_before, 6),
            "also_zero_caps": [
                name
                for name, units in (
                    ("max_single_name_weight", u_single),
                    ("max_sector_exposure", u_sector),
                    ("gross_limit", u_gross),
                    ("net_limit", u_net),
                    ("max_leverage", u_lev),
                    ("available_cash_after_fees", u_cash_after_fees),
                    ("initial_margin", u_margin),
                )
                if units == 0
            ],
            "constraint_unit_caps": {
                "requested_units": req_units,
                "target_remaining": u_target_cap,
                "gross_limit": u_gross,
                "max_leverage": u_lev,
                "net_limit": u_net,
                "max_single_name_weight": u_single,
                **(
                    {"max_sector_exposure": u_sector}
                    if u_sector is not None
                    else {}
                ),
                "available_cash_after_fees": u_cash_after_fees,
                "initial_margin": u_margin,
            },
        }

    SUBMISSION_SIZING_EVIDENCE_MAX_BYTES = 320

    @classmethod
    def _compact_submission_sizing_evidence(
        cls, sizing_ev: Mapping[str, Any] | None
    ) -> dict[str, Any] | None:
        """Compact submission sizing evidence for persisted event/ledger metadata (<= 320 bytes)."""
        if not isinstance(sizing_ev, Mapping) or not sizing_ev:
            return None
        binding = str(sizing_ev.get("binding_limit") or "requested_quantity")
        if len(binding) > 64:
            binding = binding[:64]
        compact: dict[str, Any] = {
            "dated_price": sizing_ev.get("dated_price"),
            "capital": sizing_ev.get("capital"),
            "requested_units": int(sizing_ev.get("requested_units") or 0),
            "permitted_units": int(sizing_ev.get("permitted_units") or 0),
            "binding_limit": binding,
            "fee_inclusive_required_cash": sizing_ev.get("fee_inclusive_required_cash"),
            "remaining_cash": sizing_ev.get("remaining_cash"),
            "after_trade_concentration": sizing_ev.get("after_trade_concentration"),
        }
        res_applied = int(sizing_ev.get("reservations_applied") or 0)
        if res_applied > 0:
            compact["reservations_applied"] = res_applied
        encoded = json.dumps(compact, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(encoded) > cls.SUBMISSION_SIZING_EVIDENCE_MAX_BYTES:
            raise ValueError(
                f"_compact_submission_sizing_evidence exceeded {cls.SUBMISSION_SIZING_EVIDENCE_MAX_BYTES} bytes ({len(encoded)})"
            )
        return compact

    def _reject_invalid_paper_fill(
        self,
        symbol: str,
        action: str,
        *,
        reason: str,
        broker_submission_status: str = "invalid_paper_fill",
        submitted_to_broker: bool = False,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        if not submitted_to_broker:
            sig_id = str((metadata or {}).get("signal_id") or "").strip() or None
            self._release_current_signal_reservation(sig_id)
        diagnostic = {
            "reject_reason": reason,
            "rejection_status": "rejected",
            "order_status": "rejected",
            "rejected_order_count": 1,
        }
        if metadata:
            diagnostic.update(dict(metadata))
        self._publish(
            "order_rejection",
            str(symbol),
            0.0,
            action,
            broker_submission_status=broker_submission_status,
            submitted_to_broker=submitted_to_broker,
            metadata=diagnostic,
        )

    @staticmethod
    def _is_uncertain_broker_error(exc: Exception) -> bool:
        if getattr(exc, "uncertain_outcome", False) is True:
            return True
        if getattr(exc, "definitive_rejection", False) is True or getattr(exc, "uncertain_outcome", None) is False:
            return False
        if isinstance(exc, urllib.error.HTTPError):
            code = int(getattr(exc, "code", 0) or 0)
            return not (400 <= code < 500 and code not in {408, 425, 429})
        if isinstance(
            exc,
            (
                TimeoutError,
                ConnectionError,
                urllib.error.URLError,
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                LookupError,
            ),
        ):
            return True
        msg_lower = str(exc).lower()
        if any(
            tok in msg_lower
            for tok in (
                "timeout",
                "timed out",
                "connection",
                "broken pipe",
                "eof",
                "reset",
                "aborted",
                "decode",
                "json",
                "parse",
                "malformed",
                "non-object",
                "read",
                "incomplete",
                "missing order",
                "uncertain",
                "ambiguous",
            )
        ):
            return True
        if "broker http " in msg_lower:
            after = msg_lower.split("broker http ", 1)[1].strip()
            code_token = after[:3]
            if code_token.isdigit():
                code = int(code_token)
                return not (400 <= code < 500 and code not in {408, 425, 429})
        if any(
            tok in msg_lower
            for tok in (
                "definitive_rejection",
                "definitive rejection",
                "broker rejection",
                "order rejected",
            )
        ):
            return False
        return True

    def _hold_uncertain_broker_submission(
        self,
        clean_sig_id: str,
        *,
        symbol: str,
        native: str,
        exchange: str,
        resolved_inst_id: str,
        resolved_kind: str,
        side: str,
        qty: float,
        action: str,
        is_market: bool,
        resolved_multiplier: float,
        contract_code: str | None,
        resolved_month: str | None,
        market_price: float | None,
        limit_price: float | None,
        market_price_as_of: str,
        market_price_source: str,
        resolved_price_basis: str | None,
        base_metadata: Mapping[str, Any],
        gate_result: Mapping[str, Any],
        partial_clamped: bool,
        resized_at_submission: bool,
        resize_reason: str | None,
        requested_quantity: float,
        is_close_leg: bool,
        reason: str,
        diagnostic: str,
    ) -> dict[str, Any]:
        ref_px = float(market_price if market_price is not None else (limit_price or 0.0))
        if clean_sig_id:
            res_key = self._find_order_reservation_key(clean_sig_id)
            if res_key is None:
                self.reserve_order(
                    clean_sig_id,
                    symbol=symbol,
                    side=side,
                    quantity=qty,
                    price=ref_px if ref_px > 0 else None,
                    instrument_id=resolved_inst_id,
                    kind=resolved_kind,
                    multiplier=resolved_multiplier,
                    signal_id=clean_sig_id,
                    decision_id=str(gate_result.get("decision_id") or ""),
                    is_risk_reducing=is_close_leg,
                    metadata=self._current_signal_metadata,
                )
                res_key = self._find_order_reservation_key(clean_sig_id)
            if res_key is not None and res_key in self._order_reservations:
                self._order_reservations[res_key]["status"] = "uncertain_broker_outcome"
                self._order_reservations[res_key]["reconciliation_required"] = True
                self._order_reservations[res_key]["uncertain_reason"] = reason
            self._uncertain_broker_submissions[clean_sig_id] = {
                "signal_id": clean_sig_id,
                "symbol": str(symbol),
                "native": native,
                "exchange": exchange,
                "resolved_inst_id": resolved_inst_id,
                "resolved_kind": resolved_kind,
                "side": side,
                "qty": float(qty),
                "action": action,
                "is_market": is_market,
                "resolved_multiplier": float(resolved_multiplier),
                "contract_code": contract_code,
                "resolved_month": resolved_month,
                "market_price": market_price,
                "limit_price": limit_price,
                "market_price_as_of": market_price_as_of,
                "market_price_source": market_price_source,
                "resolved_price_basis": resolved_price_basis,
                "base_metadata": dict(base_metadata),
                "gate_result": dict(gate_result),
                "partial_clamped": partial_clamped,
                "resized_at_submission": resized_at_submission,
                "resize_reason": resize_reason,
                "requested_quantity": float(requested_quantity),
                "reason": reason,
                "diagnostic": diagnostic,
            }
        outcome = {
            "status": "uncertain_broker_outcome",
            "reason": reason,
            "broker_outcome": "uncertain",
            "reconciliation_required": True,
            "reservation_released": False,
            "submitted_to_broker": True,
            "diagnostic": diagnostic,
        }
        self._last_submission_outcome = dict(outcome)
        return outcome

    def reconcile_uncertain_broker_order(
        self,
        signal_id: str,
        *,
        outcome: str,
        fill_price: float | None = None,
        fill_qty: float | None = None,
        order_id: str | None = None,
    ) -> dict[str, Any]:
        """Reconcile an uncertain broker outcome ('rejected'/'cancelled'/'not_found' or 'filled')."""
        clean_sig = str(signal_id or "").strip()
        if not clean_sig or clean_sig not in self._uncertain_broker_submissions:
            raise KeyError(f"no uncertain broker submission pending reconciliation for {clean_sig!r}")
        clean_outcome = str(outcome or "").strip().lower()
        pending = self._uncertain_broker_submissions[clean_sig]
        if clean_outcome in {"rejected", "cancelled", "canceled", "not_found", "no_fill", "expired"}:
            self._uncertain_broker_submissions.pop(clean_sig, None)
            released = self._release_current_signal_reservation(clean_sig)
            rec = {
                "status": "reconciled_rejected",
                "signal_id": clean_sig,
                "broker_outcome": clean_outcome,
                "reservation_released": released is not None,
                "reconciliation_required": False,
                "submitted_to_broker": True,
            }
            self._last_submission_outcome = dict(rec)
            return rec
        if clean_outcome != "filled":
            raise ValueError(f"unsupported reconciliation outcome {outcome!r}")

        raw_px = fill_price if fill_price is not None else (pending.get("market_price") or pending.get("limit_price"))
        raw_qty = fill_qty if fill_qty is not None else pending.get("qty")
        resolved_fill_price = _finite_float(raw_px, field="Taiwan reconciled broker fill_price", positive=True)
        resolved_fill_qty = _finite_float(raw_qty, field="Taiwan reconciled broker fill_qty", positive=True)
        symbol = str(pending["symbol"])
        native = str(pending["native"])
        exchange = str(pending["exchange"])
        resolved_inst_id = str(pending["resolved_inst_id"])
        resolved_kind = str(pending["resolved_kind"])
        side = str(pending["side"])
        action = str(pending["action"])
        is_market = bool(pending["is_market"])
        resolved_multiplier = float(pending["resolved_multiplier"])
        contract_code = pending.get("contract_code")
        resolved_month = pending.get("resolved_month")
        market_price_as_of = str(pending.get("market_price_as_of") or _iso_now())
        market_price_source = str(pending.get("market_price_source") or "paper_reconciled_fill")
        base_metadata = dict(pending["base_metadata"])
        gate_result = dict(pending["gate_result"])
        partial_clamped = bool(pending["partial_clamped"])
        resized_at_submission = bool(pending["resized_at_submission"])
        resize_reason = pending.get("resize_reason")
        requested_quantity = float(pending["requested_quantity"])
        resolved_order_id = str(order_id or f"reconciled-{clean_sig}")

        if resolved_kind == "cash_share":
            current_quantity = self._taiwan_underlying_holding_quantity(native, exchange)
            rec_filled_at = (
                str(pending.get("filled_at") or pending.get("submitted_at") or "").strip()
                or (market_price_as_of if is_market else self._current_clock_iso())
            )
            rec_price_as_of = market_price_as_of if is_market else _iso_now()
            # Clamp a sell against the holding in the fill's own session units.
            clamp_quantity, in_post_units = self._holding_in_fill_units(
                symbol, current_quantity, is_market=is_market,
                price_as_of=rec_price_as_of, filled_at=rec_filled_at,
            )
            if side == "sell" and resolved_fill_qty > clamp_quantity:
                resolved_fill_qty = float(clamp_quantity)
                partial_clamped = True
            signed_fill_qty = resolved_fill_qty if side == "buy" else -resolved_fill_qty
            current_cash = _finite_float(self._cash, field="Taiwan current cash")
            next_quantity = current_quantity + signed_fill_qty
            if (
                side == "sell" and not in_post_units
                and (next_quantity < 0 or abs(next_quantity) <= 1e-12)
            ):
                next_quantity = 0.0
            fill_commission, fill_tax = cash_share_costs(symbol, side, resolved_fill_qty, resolved_fill_price)
            next_cash = current_cash - (signed_fill_qty * resolved_fill_price) - fill_commission - fill_tax
            if not math.isfinite(next_quantity) or not math.isfinite(next_cash):
                raise ValueError("Taiwan reconciled broker fill produces non-finite ledger values")
            booked_quantity = self._commit_fill(
                symbol,
                next_quantity=next_quantity,
                next_cash=next_cash,
                cost_delta=fill_commission + fill_tax,
                execution_price=resolved_fill_price,
                price_as_of=rec_price_as_of,
                price_source=market_price_source if is_market else "paper_limit_fill",
                is_market=is_market,
                filled_at=rec_filled_at,
            )
            if booked_quantity is not None:
                next_quantity = booked_quantity
            fill_metadata: dict[str, Any] = {
                **base_metadata,
                "broker_order_id": resolved_order_id,
                "shioaji_trade_id": resolved_order_id,
                "instrument_id": resolved_inst_id,
                "kind": "cash_share",
                "multiplier": 1.0,
                "fee": fill_commission,
                "tax": fill_tax,
                "fill_quantity": float(resolved_fill_qty),
                "fill_price": float(resolved_fill_price),
                "position_quantity_before": float(current_quantity),
                "position_quantity_after": float(next_quantity),
                "cash_before": float(current_cash),
                "cash_after": float(self._cash),
                "risk_status": gate_result.get("risk_status"),
                "risk_gate_status": gate_result.get("risk_status"),
                "risk_decision_id": gate_result.get("decision_id"),
                "decision_id": gate_result.get("decision_id"),
                "reconciled_from_uncertain_broker_outcome": True,
            }
            if partial_clamped:
                fill_metadata["paper_order_partial_clamped"] = True
                fill_metadata["requested_quantity"] = float(requested_quantity)
                fill_metadata["clamped_quantity"] = float(resolved_fill_qty)
        else:
            signed_fill_qty = resolved_fill_qty if side == "buy" else -resolved_fill_qty
            fut_fill_info = self._commit_futures_fill(
                symbol=symbol,
                underlying=native,
                instrument_id=resolved_inst_id,
                contract=contract_code,
                contract_month=resolved_month,
                multiplier=resolved_multiplier,
                signed_fill_qty=signed_fill_qty,
                fill_price=resolved_fill_price,
                price_as_of=market_price_as_of,
                price_source=market_price_source or "futures_daily_settlement_prev_session",
            )
            fill_metadata = {
                **base_metadata,
                "broker_order_id": resolved_order_id,
                "shioaji_trade_id": resolved_order_id,
                "instrument_id": resolved_inst_id,
                "kind": "stock_future",
                "multiplier": resolved_multiplier,
                "contract_month": resolved_month,
                "fee": fut_fill_info["fee"],
                "tax": fut_fill_info["tax"],
                "fill_quantity": float(resolved_fill_qty),
                "fill_price": float(resolved_fill_price),
                "position_quantity_before": float(fut_fill_info["position_quantity_before"]),
                "position_quantity_after": float(fut_fill_info["position_quantity"]),
                "initial_margin_reserved": fut_fill_info["initial_margin_reserved"],
                "price_basis": "futures_daily_settlement_prev_session",
                "position_quantity": fut_fill_info["position_quantity"],
                "realized_pnl_delta": fut_fill_info["realized_delta"],
                "risk_status": gate_result.get("risk_status"),
                "risk_gate_status": gate_result.get("risk_status"),
                "risk_decision_id": gate_result.get("decision_id"),
                "decision_id": gate_result.get("decision_id"),
                "reconciled_from_uncertain_broker_outcome": True,
            }
        if resized_at_submission:
            fill_metadata["resized_at_submission"] = True
            fill_metadata["original_quantity"] = float(requested_quantity)
            fill_metadata["resized_quantity"] = float(resolved_fill_qty)
            fill_metadata["resize_reason"] = resize_reason
            fill_metadata["binding_limit"] = resize_reason
        fill_metadata["risk_policy_id"] = gate_result.get("risk_policy_id")
        fill_metadata["risk_policy_version"] = gate_result.get("risk_policy_version")
        fill_metadata["risk_policy_digest"] = gate_result.get("risk_policy_digest")
        compact_fill_ev = self._compact_submission_sizing_evidence(gate_result.get("sizing_evidence"))
        if compact_fill_ev is not None:
            fill_metadata["submission_sizing_evidence"] = compact_fill_ev
        self._uncertain_broker_submissions.pop(clean_sig, None)
        released_res = self._release_current_signal_reservation(clean_sig)
        completed = self._record_completed_submission(
            clean_sig,
            {
                "status": "filled",
                "reconciled": True,
                "order_id": resolved_order_id,
                "symbol": symbol,
                "instrument_id": resolved_inst_id,
                "side": side,
                "requested_quantity": float(requested_quantity),
                "fill_quantity": float(resolved_fill_qty),
                "fill_price": float(resolved_fill_price),
                "resized_at_submission": resized_at_submission,
                "resize_reason": resize_reason,
                "submitted_to_broker": True,
                "reservation_released": True,
                "reconciliation_required": False,
                "risk_policy_id": gate_result.get("risk_policy_id"),
                "risk_policy_version": gate_result.get("risk_policy_version"),
            },
            extra_ids=((released_res or {}).get("reservation_id"), (released_res or {}).get("signal_id")),
        )
        self._publish(
            "paper_fill_simulated",
            symbol,
            signed_fill_qty,
            action,
            broker_submission_status="filled",
            submitted_to_broker=True,
            metadata=fill_metadata,
        )
        return completed

    def SubmitTaiwanBrokerOrder(  # noqa: N802
        self,
        symbol: str,
        *,
        signal_id: str,
        side: str,
        quantity: float,
        quantity_type: str,
        action: str,
        order_type: str = "MARKET",
        limit_price: float | None = None,
        instrument_id: str | None = None,
        kind: str | None = None,
        multiplier: float | None = None,
        contract_month: str | None = None,
        price_basis: str | None = None,
    ) -> None:
        """Place a Taiwan paper order (cash_share or stock_future) via risk gate and broker."""
        parsed_sym = self._try_parse_instrument_id(str(symbol))
        resolved_inst_id = str(
            instrument_id
            or self._current_signal_metadata.get("instrument_id")
            or (parsed_sym["instrument_id"] if parsed_sym else "")
        ).strip()
        parsed_inst = self._try_parse_instrument_id(resolved_inst_id) if resolved_inst_id else None
        resolved_kind = str(
            kind
            or self._current_signal_metadata.get("kind")
            or self._current_signal_metadata.get("instrument_kind")
            or (parsed_inst["kind"] if parsed_inst else "cash_share")
        ).strip().lower()
        if resolved_inst_id.startswith("ssf:"):
            resolved_kind = "stock_future"

        if parsed_sym is not None and parsed_sym["kind"] == "stock_future":
            contract_code = str(parsed_sym["contract"])
            native = str(
                self._current_signal_metadata.get("underlying")
                or _PILOT_FUTURES_PROFILES.get(contract_code, {}).get("underlying")
                or contract_code
            )
            exchange = "TAIFEX"
        else:
            native, exchange = normalize_taiwan_symbol(symbol)

        if not resolved_inst_id:
            resolved_inst_id = f"eq:{native}"

        matched_cand: Mapping[str, Any] = {}
        raw_cands = (
            self._current_signal_metadata.get("candidates")
            or self._current_signal_metadata.get("admitted_candidates")
        )
        if isinstance(raw_cands, (list, tuple)):
            for cand in raw_cands:
                if not isinstance(cand, Mapping):
                    continue
                if str(cand.get("instrument_id") or "").strip() == resolved_inst_id:
                    matched_cand = cand
                    break

        contract_code = None
        resolved_month = str(
            contract_month
            or self._current_signal_metadata.get("contract_month")
            or matched_cand.get("contract_month")
            or (parsed_inst.get("contract_month") if parsed_inst else "")
            or ""
        ).strip() or None
        if resolved_kind == "stock_future":
            contract_code = str(
                (parsed_inst.get("contract") if parsed_inst else None)
                or self._current_signal_metadata.get("contract")
                or matched_cand.get("contract")
                or _PILOT_UNDERLYING_TO_CONTRACT.get(native, "")
            ).strip().upper() or None
            prof = self._futures_contract_profile(
                contract_code,
                underlying=native,
                multiplier=multiplier or matched_cand.get("multiplier"),
                metadata={** dict(matched_cand), **self._current_signal_metadata},
            )
            resolved_multiplier = float(prof["multiplier"])
            exchange = "TAIFEX"
            sec_type = "future"
        else:
            resolved_multiplier = 1.0
            sec_type = "equity"

        base_metadata: dict[str, Any] = {
            "signal_id": signal_id,
            "adapter": "shioaji",
            "broker": "shioaji_paper",
            "venue": "shioaji_paper",
            "exchange": exchange,
            "contract_symbol": contract_code or native,
            "sec_type": sec_type,
            "currency": "TWD",
            "side": side,
            "instrument_id": resolved_inst_id,
            "kind": resolved_kind,
            "requested_quantity": quantity,
            "order_submitted_at": _iso_now(),
        }
        if resolved_kind == "stock_future":
            base_metadata["multiplier"] = resolved_multiplier
            if resolved_month:
                base_metadata["contract_month"] = resolved_month

        clean_sig_id = str(
            signal_id
            or self._current_signal_metadata.get("signal_id")
            or self._current_signal_metadata.get("reservation_id")
            or ""
        ).strip()
        if clean_sig_id and clean_sig_id in self._completed_signal_submissions:
            prev_outcome = dict(self._completed_signal_submissions[clean_sig_id])
            self._release_current_signal_reservation(clean_sig_id)
            dup_meta = {
                **base_metadata,
                "duplicate_retry": True,
                "idempotent_skip": True,
                "reason": "duplicate_signal_retry",
                "reason_code": "duplicate_signal_retry",
                "original_outcome": prev_outcome,
            }
            self._last_submission_outcome = {
                **prev_outcome,
                "duplicate_retry": True,
                "idempotent_skip": True,
                "submitted_to_broker": False,
            }
            self._publish(
                "paper_order_simulated",
                str(symbol),
                0.0,
                action,
                broker_submission_status="duplicate_signal_retry",
                submitted_to_broker=False,
                metadata=dup_meta,
            )
            log.info("[%s] TW duplicate signal retry skipped for %s (%s)", signal_id, symbol, resolved_inst_id)
            return

        if clean_sig_id and clean_sig_id in self._uncertain_broker_submissions:
            unc_pending = self._uncertain_broker_submissions[clean_sig_id]
            unc_meta = {
                **base_metadata,
                "reason": "uncertain_broker_outcome_pending_reconciliation",
                "reject_reason": "uncertain_broker_outcome_pending_reconciliation",
                "rejection_status": "rejected",
                "order_status": "rejected",
                "broker_outcome": "uncertain",
                "reconciliation_required": True,
                "reservation_released": False,
                "duplicate_retry": True,
                "rejected_order_count": 1,
                "original_uncertain_reason": unc_pending.get("reason"),
            }
            self._last_submission_outcome = {
                "status": "uncertain_broker_outcome",
                "reason": "uncertain_broker_outcome_pending_reconciliation",
                "broker_outcome": "uncertain",
                "reconciliation_required": True,
                "reservation_released": False,
                "duplicate_retry": True,
                "submitted_to_broker": False,
            }
            self._publish(
                "order_rejection",
                str(symbol),
                0.0,
                action,
                broker_submission_status="uncertain_broker_outcome_pending_reconciliation",
                submitted_to_broker=False,
                metadata=unc_meta,
            )
            log.warning(
                "[%s] TW retry blocked pending reconciliation of uncertain broker outcome for %s",
                signal_id,
                symbol,
            )
            return

        allowed_qtypes = ("SHARES", "CONTRACTS") if resolved_kind == "stock_future" else ("SHARES",)
        if quantity_type not in allowed_qtypes:
            self._release_current_signal_reservation(clean_sig_id)
            self._last_submission_outcome = {
                "status": "rejected",
                "reason": "tw_unsupported_quantity_type",
                "submitted_to_broker": False,
                "reservation_released": True,
            }
            self._publish(
                "order_rejection", str(symbol), 0.0, action,
                broker_submission_status="tw_unsupported_quantity_type",
                submitted_to_broker=False,
                metadata={**base_metadata, "rejected_order_count": 1,
                          "quantity_type": quantity_type,
                          "reservation_released": True},
            )
            log.warning("[%s] TW order rejected: unsupported quantity_type=%s", signal_id, quantity_type)
            return

        is_market = str(order_type or "MARKET").lower() == "market"
        market_price: float | None = None
        market_price_as_of = ""
        market_price_source = ""
        resolved_price_basis = str(
            price_basis
            or self._current_signal_metadata.get("price_basis")
            or matched_cand.get("price_basis")
            or ""
        ).strip() or None

        if resolved_kind == "stock_future":
            try:
                qty = _finite_float(
                    quantity,
                    field="Taiwan futures order quantity",
                    positive=True,
                )
            except ValueError as exc:
                self._release_current_signal_reservation(clean_sig_id)
                self._last_submission_outcome = {
                    "status": "rejected",
                    "reason": "invalid_taiwan_order_input",
                    "submitted_to_broker": False,
                    "reservation_released": True,
                }
                self._reject_invalid_paper_fill(
                    str(symbol),
                    action,
                    reason="invalid_taiwan_order_input",
                    broker_submission_status="tw_invalid_order_input",
                    metadata={**base_metadata, "diagnostic": str(exc), "reservation_released": True},
                )
                return
            cand_settlement_price = (
                matched_cand.get("futures_settlement_price")
                if matched_cand.get("futures_settlement_price") is not None
                else matched_cand.get("settlement_price")
            )
            if (
                cand_settlement_price is None
                and str(matched_cand.get("price_basis") or "").strip()
                == "futures_daily_settlement_prev_session"
            ):
                cand_settlement_price = matched_cand.get("price")
            raw_fut_price = (
                self._current_signal_metadata.get("futures_settlement_price")
                if self._current_signal_metadata.get("futures_settlement_price") is not None
                else (
                    self._current_signal_metadata.get("settlement_price")
                    if self._current_signal_metadata.get("settlement_price") is not None
                    else cand_settlement_price
                )
            )
            try:
                market_price = (
                    _finite_float(raw_fut_price, field="futures settlement price", positive=True)
                    if raw_fut_price is not None
                    else None
                )
            except ValueError:
                market_price = None
            market_price_as_of = str(
                self._current_signal_metadata.get("price_date")
                or self._current_signal_metadata.get("settlement_date")
                or matched_cand.get("price_date")
                or matched_cand.get("settlement_date")
                or ""
            ).strip()
            market_price_source = str(
                self._current_signal_metadata.get("price_source")
                or self._current_signal_metadata.get("market_price_source")
                or matched_cand.get("price_source")
                or resolved_price_basis
                or ""
            ).strip()
            holding_quantity = 0.0
        else:
            try:
                qty = _finite_float(
                    quantity,
                    field="Taiwan order quantity",
                    positive=True,
                )
                if is_market:
                    market_price = _finite_float(
                        self._current_signal_metadata.get("market_price"),
                        field="Taiwan admitted market_price",
                        positive=True,
                    )
                    market_price_as_of = str(
                        self._current_signal_metadata.get("market_price_as_of") or ""
                    ).strip()
                    market_price_source = str(
                        self._current_signal_metadata.get("market_price_source") or ""
                    ).strip()
                    if not market_price_as_of or not market_price_source:
                        raise ValueError(
                            "Taiwan MARKET order requires an admitted market price "
                            "(market_price, market_price_as_of, market_price_source) "
                            "from the signal"
                        )
                if limit_price is not None:
                    limit_price = _finite_float(
                        limit_price,
                        field="Taiwan limit price",
                        positive=True,
                    )
                holding_quantity = self._taiwan_underlying_holding_quantity(native, exchange)
            except ValueError as exc:
                self._release_current_signal_reservation(clean_sig_id)
                self._last_submission_outcome = {
                    "status": "rejected",
                    "reason": "invalid_taiwan_order_input",
                    "submitted_to_broker": False,
                    "reservation_released": True,
                }
                self._reject_invalid_paper_fill(
                    str(symbol),
                    action,
                    reason="invalid_taiwan_order_input",
                    broker_submission_status="tw_invalid_order_input",
                    metadata={**base_metadata, "diagnostic": str(exc), "reservation_released": True},
                )
                log.warning("[%s] TW order rejected before broker: %s", signal_id, exc)
                return

        requested_quantity = float(qty)
        partial_clamped = False
        resized_at_submission = False
        resize_reason: str | None = None
        exp_dec_ctx = (
            self._current_signal_metadata.get("expression_decision")
            if isinstance(self._current_signal_metadata.get("expression_decision"), Mapping)
            else {}
        )
        is_close_leg = bool(
            self._current_signal_metadata.get("close_leg")
            or self._current_signal_metadata.get("reason_code") == "close_leg"
            or exp_dec_ctx.get("reason_code") == "close_leg"
        )
        reserved_close_qty = self._reserved_close_quantity_for(
            resolved_inst_id, native, side=side, exclude_id=clean_sig_id
        )

        if resolved_kind == "cash_share" and side == "sell":
            # The order is in its own session's units; the book may already be in
            # post-action units.
            holding_in_order_units, _post = self._holding_in_fill_units(
                str(symbol), float(holding_quantity), is_market=is_market,
                price_as_of=market_price_as_of if is_market else None,
            )
            effective_holding_quantity = float(holding_in_order_units) - reserved_close_qty
            if effective_holding_quantity <= 0:
                released_res = self._release_current_signal_reservation(clean_sig_id)
                if is_close_leg:
                    noop_meta = {
                        **base_metadata,
                        "no_trade_at_submission": True,
                        "order_status": "not_submitted",
                        "decision_status": "no_order",
                        "reason": "position_already_closed",
                        "reason_code": "position_already_closed",
                        "binding_limit": "position_already_closed",
                        "requested_quantity": requested_quantity,
                        "holding_quantity": float(holding_quantity),
                        "reserved_close_quantity": float(reserved_close_qty),
                        "permitted_units": 0,
                        "reservation_released": True,
                    }
                    self._record_completed_submission(
                        clean_sig_id,
                        {
                            "status": "no_trade",
                            "reason": "position_already_closed",
                            "binding_limit": "position_already_closed",
                            "requested_quantity": requested_quantity,
                            "permitted_units": 0,
                            "submitted_to_broker": False,
                            "reservation_released": True,
                        },
                        extra_ids=((released_res or {}).get("reservation_id"), (released_res or {}).get("signal_id")),
                    )
                    self._publish(
                        "paper_order_simulated",
                        str(symbol),
                        0.0,
                        action,
                        broker_submission_status="position_already_closed",
                        submitted_to_broker=False,
                        metadata=noop_meta,
                    )
                    return
                self._last_submission_outcome = {
                    "status": "rejected",
                    "reason": "sell_without_holdings",
                    "binding_limit": "sell_without_holdings",
                    "requested_quantity": requested_quantity,
                    "permitted_units": 0,
                    "submitted_to_broker": False,
                    "reservation_released": True,
                }
                self._publish(
                    "order_rejection",
                    str(symbol),
                    0.0,
                    action,
                    broker_submission_status="sell_without_holdings",
                    submitted_to_broker=False,
                    metadata={
                        **base_metadata,
                        "reason": "sell_without_holdings",
                        "reject_reason": "sell_without_holdings",
                        "rejection_status": "rejected",
                        "order_status": "rejected",
                        "risk_status": "rejected",
                        "risk_reason": "sell_without_holdings",
                        "rejected_order_count": 1,
                        "requested_quantity": requested_quantity,
                        "holding_quantity": float(effective_holding_quantity),
                        "reserved_close_quantity": float(reserved_close_qty),
                        "reservation_released": True,
                    },
                )
                log.warning(
                    "[%s] TW sell rejected without holdings for %s (requested=%s, holding=%s)",
                    signal_id,
                    symbol,
                    requested_quantity,
                    effective_holding_quantity,
                )
                return
            if qty > effective_holding_quantity:
                qty = float(effective_holding_quantity)
                partial_clamped = True
                resized_at_submission = True
                resize_reason = "available_holding_quantity"
        elif resolved_kind == "stock_future" and is_close_leg:
            binding_id_for_pos = self._resolve_persona_binding_id()
            fut_pos = self._instrument_positions.get((binding_id_for_pos, native, resolved_inst_id))
            fut_q_before = float(fut_pos.get("quantity", 0.0)) if fut_pos else 0.0
            removable_fut = (
                max(0.0, abs(fut_q_before) - reserved_close_qty)
                if ((fut_q_before > 0 and side == "sell") or (fut_q_before < 0 and side == "buy"))
                else 0.0
            )
            if removable_fut <= 0:
                released_res = self._release_current_signal_reservation(clean_sig_id)
                noop_meta = {
                    **base_metadata,
                    "no_trade_at_submission": True,
                    "order_status": "not_submitted",
                    "decision_status": "no_order",
                    "reason": "position_already_closed",
                    "reason_code": "position_already_closed",
                    "binding_limit": "position_already_closed",
                    "requested_quantity": requested_quantity,
                    "holding_quantity": float(fut_q_before),
                    "reserved_close_quantity": float(reserved_close_qty),
                    "permitted_units": 0,
                    "reservation_released": True,
                }
                self._record_completed_submission(
                    clean_sig_id,
                    {
                        "status": "no_trade",
                        "reason": "position_already_closed",
                        "binding_limit": "position_already_closed",
                        "requested_quantity": requested_quantity,
                        "permitted_units": 0,
                        "submitted_to_broker": False,
                        "reservation_released": True,
                    },
                    extra_ids=((released_res or {}).get("reservation_id"), (released_res or {}).get("signal_id")),
                )
                self._publish(
                    "paper_order_simulated",
                    str(symbol),
                    0.0,
                    action,
                    broker_submission_status="position_already_closed",
                    submitted_to_broker=False,
                    metadata=noop_meta,
                )
                return
            if qty > removable_fut:
                qty = float(removable_fut)
                partial_clamped = True
                resized_at_submission = True
                resize_reason = "holdings_reduced_preserve_risk_reducing_exit"

        gate_result = self.EvaluateOrderRiskGate(
            symbol=str(symbol),
            side=side,
            quantity=qty,
            price=market_price if market_price is not None else limit_price,
            instrument_id=resolved_inst_id,
            kind=resolved_kind,
            multiplier=resolved_multiplier,
            contract=contract_code,
            contract_month=resolved_month,
            price_basis=resolved_price_basis,
            price_source=market_price_source,
            price_as_of=market_price_as_of,
            signal_id=clean_sig_id,
            is_market=is_market,
        )
        sizing_ev = gate_result.get("sizing_evidence") if isinstance(gate_result.get("sizing_evidence"), Mapping) else {}
        permitted_units = sizing_ev.get("permitted_units")
        recheck_flag = self._current_signal_metadata.get("recheck_sizing_at_submission")
        recheck_enabled = (
            False
            if recheck_flag is False
            else bool(
                recheck_flag
                or self._current_signal_metadata.get("resize_at_submission")
                or "pre_trade_sizing" in self._current_signal_metadata
                or "expression_decision" in self._current_signal_metadata
                or is_close_leg
                or (clean_sig_id and self._find_order_reservation_key(clean_sig_id) is not None)
                or (gate_result.get("drawdown_ladder") or {}).get("state") == LADDER_HALVED
                or (
                    gate_result.get("reason") == "max_sector_exposure"
                    and permitted_units is not None
                    and int(permitted_units) > 0
                )
            )
        )
        hard_non_sizing_reasons = {
            "starting_cash_unavailable",
            "risk_policy_unavailable",
            "settlement_pending",
            "margin_call_active",
            "drawdown_risk_off",
            "instrument_not_in_candidates",
            "price_stale",
            "asset_class_not_allowed",
            "turnover_limit",
            "turnover_unavailable",
            "liquidity_order_pct_adv_breach",
            "liquidity_min_adv_breach",
            "liquidity_unavailable",
            "sector_exposures_unavailable",
        }
        if (
            recheck_enabled
            and permitted_units is not None
            and gate_result.get("reason") not in hard_non_sizing_reasons
            and int(permitted_units) < int(round(qty))
        ):
            if int(permitted_units) > 0:
                first_req_fee_cash = sizing_ev.get("requested_fee_inclusive_cash")
                qty = float(int(permitted_units))
                partial_clamped = True
                resized_at_submission = True
                resize_reason = str(
                    sizing_ev.get("binding_limit")
                    or gate_result.get("reason")
                    or "submission_risk_budget_recheck"
                )
                gate_result = self.EvaluateOrderRiskGate(
                    symbol=str(symbol),
                    side=side,
                    quantity=qty,
                    price=market_price if market_price is not None else limit_price,
                    instrument_id=resolved_inst_id,
                    kind=resolved_kind,
                    multiplier=resolved_multiplier,
                    contract=contract_code,
                    contract_month=resolved_month,
                    price_basis=resolved_price_basis,
                    price_source=market_price_source,
                    price_as_of=market_price_as_of,
                    signal_id=clean_sig_id,
                    is_market=is_market,
                )
                if isinstance(gate_result.get("sizing_evidence"), Mapping):
                    sizing_ev = {
                        **dict(gate_result["sizing_evidence"]),
                        "requested_units": int(round(requested_quantity)),
                        "permitted_units": int(permitted_units),
                        "binding_limit": resize_reason,
                    }
                    if first_req_fee_cash is not None:
                        sizing_ev["requested_fee_inclusive_cash"] = first_req_fee_cash
                    gate_result["sizing_evidence"] = sizing_ev
                    gate_result["permitted_units"] = int(permitted_units)
                    gate_result["binding_limit"] = resize_reason
            elif (
                sizing_ev.get("binding_limit")
                in {"already_at_target", "position_already_closed", "target_notional", "existing_holdings_target_notional"}
                or self._current_signal_metadata.get("no_trade_on_zero_permitted") is True
            ):
                released_res = self._release_current_signal_reservation(clean_sig_id)
                nt_reason = str(sizing_ev.get("binding_limit") or gate_result.get("reason") or "no_feasible_instrument")
                compact_noop_ev = self._compact_submission_sizing_evidence(sizing_ev)
                noop_meta = {
                    **base_metadata,
                    "no_trade_at_submission": True,
                    "order_status": "not_submitted",
                    "decision_status": "no_order",
                    "reason": nt_reason,
                    "reason_code": nt_reason,
                    "binding_limit": nt_reason,
                    "requested_quantity": requested_quantity,
                    "permitted_units": 0,
                    "reservation_released": True,
                    "risk_policy_id": gate_result.get("risk_policy_id"),
                    "risk_policy_version": gate_result.get("risk_policy_version"),
                    "risk_policy_digest": gate_result.get("risk_policy_digest"),
                    "submission_sizing_evidence": compact_noop_ev,
                    **(
                        {
                            # Keep the existing compact sizing payload's 320-byte
                            # contract; these bounded diagnostics accompany only
                            # the already-at-target no-trade event.
                            "no_trade_sizing_evidence": {
                                key: sizing_ev[key]
                                for key in (
                                    "target_notional",
                                    "existing_same_direction_exposure",
                                    "existing_same_direction_weight",
                                    "also_zero_caps",
                                )
                            }
                        }
                        if nt_reason == "already_at_target"
                        else {}
                    ),
                }
                self._last_risk_gate_result = gate_result
                self._record_completed_submission(
                    clean_sig_id,
                    {
                        "status": "no_trade",
                        "reason": nt_reason,
                        "binding_limit": nt_reason,
                        "requested_quantity": requested_quantity,
                        "permitted_units": 0,
                        "submitted_to_broker": False,
                        "reservation_released": True,
                    },
                    extra_ids=((released_res or {}).get("reservation_id"), (released_res or {}).get("signal_id")),
                )
                self._publish(
                    "paper_order_simulated",
                    str(symbol),
                    0.0,
                    action,
                    broker_submission_status="no_trade_at_submission",
                    submitted_to_broker=False,
                    metadata=noop_meta,
                )
                return
            elif int(permitted_units) <= 0 and gate_result.get("accepted"):
                gate_result = {
                    **gate_result,
                    "accepted": False,
                    "risk_status": "rejected",
                    "reason": str(sizing_ev.get("binding_limit") or "no_feasible_instrument"),
                }

        self._last_risk_gate_result = gate_result
        if not gate_result["accepted"]:
            self._release_current_signal_reservation(clean_sig_id)
            reason = str(gate_result["reason"])
            compact_rej_ev = self._compact_submission_sizing_evidence(sizing_ev)
            rej_meta = {
                **base_metadata,
                "reason": reason,
                "reject_reason": reason,
                "rejection_status": "rejected",
                "order_status": "rejected",
                "risk_status": "rejected",
                "risk_reason": reason,
                "risk_gate_evaluated": True,
                "required": gate_result["required"],
                "available": gate_result["available"],
                "limit": gate_result["limit"],
                **(
                    {"diagnostic": gate_result["diagnostic"]}
                    if gate_result.get("diagnostic")
                    else {}
                ),
                "instrument_id": resolved_inst_id,
                "decision_id": gate_result["decision_id"],
                "risk_decision_id": gate_result["decision_id"],
                "rejected_order_count": 1,
                "requested_quantity": requested_quantity,
                "permitted_units": int(sizing_ev.get("permitted_units", 0)) if sizing_ev else 0,
                "binding_limit": str(sizing_ev.get("binding_limit") or reason),
                "reservation_released": True,
                "risk_policy_id": gate_result.get("risk_policy_id"),
                "risk_policy_version": gate_result.get("risk_policy_version"),
                "risk_policy_digest": gate_result.get("risk_policy_digest"),
                "submission_sizing_evidence": compact_rej_ev,
            }
            self._last_submission_outcome = {
                "status": "rejected",
                "reason": reason,
                "binding_limit": rej_meta["binding_limit"],
                "requested_quantity": requested_quantity,
                "permitted_units": rej_meta["permitted_units"],
                "submitted_to_broker": False,
                "reservation_released": True,
                "submission_sizing_evidence": compact_rej_ev,
            }
            self._publish(
                "order_rejection",
                str(symbol),
                0.0,
                action,
                broker_submission_status=reason,
                submitted_to_broker=False,
                metadata=rej_meta,
            )
            self._record_agora_risk_gate_rejection(
                signal_id=clean_sig_id,
                symbol=str(symbol),
                gate_result=gate_result,
            )
            log.warning(
                "[%s] TW order rejected by risk gate for %s (%s): reason=%s required=%s available=%s limit=%s",
                signal_id,
                symbol,
                resolved_inst_id,
                reason,
                gate_result["required"],
                gate_result["available"],
                gate_result["limit"],
            )
            return

        broker_url = (
            "in-process"
            if self._in_process_broker
            else os.getenv("PANTHEON_BROKER_PAPER_URL", "http://broker:8102").rstrip("/")
        )
        payload: dict[str, Any] = {
            "capital_pool_id": os.getenv("PANTHEON_CAPITAL_POOL_ID", "") or self._taiwan_capital_pool_id(),
            "strategy_id": os.getenv("PANTHEON_STRATEGY_ID", "") or "strategy-tw-session-momentum",
            "client_order_id": str(signal_id),
            "symbol": native,
            "qty": qty,
            "side": side,
            "order_type": str(order_type or "MARKET").lower(),
            "instrument_id": resolved_inst_id,
            "kind": resolved_kind,
            "multiplier": resolved_multiplier,
        }
        if resolved_month:
            payload["contract_month"] = resolved_month
        if resolved_price_basis:
            payload["price_basis"] = resolved_price_basis
        correlation_envelope = self._current_signal_metadata.get("correlation_envelope")
        if correlation_envelope is not None:
            payload["correlation_envelope"] = correlation_envelope
        if limit_price is not None:
            payload["limit_price"] = float(limit_price)
        if (is_market or resolved_kind == "stock_future") and market_price is not None:
            payload["market_price"] = float(market_price)
        try:
            order = self._post_broker_paper_order(broker_url, payload)
        except Exception as exc:
            is_uncertain = self._is_uncertain_broker_error(exc)
            if is_uncertain:
                self._hold_uncertain_broker_submission(
                    clean_sig_id,
                    symbol=str(symbol),
                    native=native,
                    exchange=exchange,
                    resolved_inst_id=resolved_inst_id,
                    resolved_kind=resolved_kind,
                    side=side,
                    qty=qty,
                    action=action,
                    is_market=is_market,
                    resolved_multiplier=resolved_multiplier,
                    contract_code=contract_code,
                    resolved_month=resolved_month,
                    market_price=market_price,
                    limit_price=limit_price,
                    market_price_as_of=market_price_as_of,
                    market_price_source=market_price_source,
                    resolved_price_basis=resolved_price_basis,
                    base_metadata=base_metadata,
                    gate_result=gate_result,
                    partial_clamped=partial_clamped,
                    resized_at_submission=resized_at_submission,
                    resize_reason=resize_reason,
                    requested_quantity=requested_quantity,
                    is_close_leg=is_close_leg,
                    reason="taiwan_broker_error",
                    diagnostic=str(exc),
                )
            else:
                self._release_current_signal_reservation(clean_sig_id)
                self._last_submission_outcome = {
                    "status": "rejected",
                    "reason": "taiwan_broker_error",
                    "broker_outcome": "definitive_rejection",
                    "reconciliation_required": False,
                    "reservation_released": True,
                    "submitted_to_broker": True,
                    "execution_error_message": str(exc),
                }
            self._publish(
                "order_rejection", str(symbol), 0.0, action,
                broker_submission_status="taiwan_broker_error",
                submitted_to_broker=True,
                metadata={
                    **base_metadata,
                    "rejected_order_count": 1,
                    "execution_error_message": str(exc),
                    "broker_outcome": "uncertain" if is_uncertain else "definitive_rejection",
                    "reconciliation_required": is_uncertain,
                    "reservation_released": not is_uncertain,
                },
            )
            log.error("[%s] TW broker order failed for %s: %s", signal_id, symbol, exc)
            return

        try:
            fill_price = _finite_float(
                order.get("fill_price"),
                field="Taiwan broker fill_price",
                positive=True,
            )
            fill_qty = _finite_float(
                order.get("fill_qty"),
                field="Taiwan broker fill_qty",
                positive=True,
            )
            if resolved_kind == "cash_share":
                current_quantity = self._taiwan_underlying_holding_quantity(native, exchange)
                limit_filled_at = (
                    str(order.get("filled_at") or order.get("updated_at") or "").strip()
                    or self._current_clock_iso()
                )
                clamp_quantity, in_post_units = self._holding_in_fill_units(
                    symbol, current_quantity, is_market=is_market,
                    price_as_of=market_price_as_of if is_market else limit_filled_at,
                    filled_at=self._current_clock_iso() if is_market else limit_filled_at,
                )
                if side == "sell" and fill_qty > clamp_quantity:
                    fill_qty = float(clamp_quantity)
                    partial_clamped = True
                signed_fill_qty = fill_qty if side == "buy" else -fill_qty
                current_cash = _finite_float(self._cash, field="Taiwan current cash")
                next_quantity = current_quantity + signed_fill_qty
                if (
                    side == "sell" and not in_post_units
                    and (next_quantity < 0 or abs(next_quantity) <= 1e-12)
                ):
                    next_quantity = 0.0
                fill_commission, fill_tax = cash_share_costs(symbol, side, fill_qty, fill_price)
                next_cash = current_cash - (signed_fill_qty * fill_price) - fill_commission - fill_tax
                if not math.isfinite(next_quantity) or not math.isfinite(next_cash):
                    raise ValueError("Taiwan broker fill produces non-finite ledger values")
            else:
                signed_fill_qty = fill_qty if side == "buy" else -fill_qty
        except (ValueError, TypeError, AttributeError) as exc:
            order_map = order if isinstance(order, Mapping) else {}
            order_status_raw = str(order_map.get("status") or order_map.get("order_status") or "").strip().lower()
            is_definitive_reject = order_status_raw in {"rejected", "cancelled", "canceled", "expired"}
            if is_definitive_reject:
                self._release_current_signal_reservation(clean_sig_id)
                self._last_submission_outcome = {
                    "status": "rejected",
                    "reason": "invalid_taiwan_broker_fill",
                    "broker_outcome": "definitive_rejection",
                    "reconciliation_required": False,
                    "reservation_released": True,
                    "submitted_to_broker": True,
                }
            else:
                self._hold_uncertain_broker_submission(
                    clean_sig_id,
                    symbol=str(symbol),
                    native=native,
                    exchange=exchange,
                    resolved_inst_id=resolved_inst_id,
                    resolved_kind=resolved_kind,
                    side=side,
                    qty=qty,
                    action=action,
                    is_market=is_market,
                    resolved_multiplier=resolved_multiplier,
                    contract_code=contract_code,
                    resolved_month=resolved_month,
                    market_price=market_price,
                    limit_price=limit_price,
                    market_price_as_of=market_price_as_of,
                    market_price_source=market_price_source,
                    resolved_price_basis=resolved_price_basis,
                    base_metadata=base_metadata,
                    gate_result=gate_result,
                    partial_clamped=partial_clamped,
                    resized_at_submission=resized_at_submission,
                    resize_reason=resize_reason,
                    requested_quantity=requested_quantity,
                    is_close_leg=is_close_leg,
                    reason="invalid_taiwan_broker_fill",
                    diagnostic=str(exc),
                )
            self._reject_invalid_paper_fill(
                str(symbol),
                action,
                reason="invalid_taiwan_broker_fill",
                broker_submission_status="tw_invalid_broker_fill",
                submitted_to_broker=True,
                metadata={
                    **base_metadata,
                    "diagnostic": str(exc),
                    "broker_fill_qty": repr(order_map.get("fill_qty")),
                    "broker_fill_price": repr(order_map.get("fill_price")),
                    "broker_outcome": "definitive_rejection" if is_definitive_reject else "uncertain",
                    "reconciliation_required": not is_definitive_reject,
                    "reservation_released": is_definitive_reject,
                },
            )
            log.error("[%s] TW broker returned invalid fill for %s: %s", signal_id, symbol, exc)
            return

        order_id = str(order.get("order_id") or "")
        if resolved_kind == "stock_future":
            fut_fill_info = self._commit_futures_fill(
                symbol=str(symbol),
                underlying=native,
                instrument_id=resolved_inst_id,
                contract=contract_code,
                contract_month=resolved_month,
                multiplier=resolved_multiplier,
                signed_fill_qty=signed_fill_qty,
                fill_price=fill_price,
                price_as_of=market_price_as_of,
                price_source=market_price_source or "futures_daily_settlement_prev_session",
            )
            fill_metadata = {
                **base_metadata,
                "broker_order_id": order_id,
                "shioaji_trade_id": order_id,
                "instrument_id": resolved_inst_id,
                "kind": "stock_future",
                "multiplier": resolved_multiplier,
                "contract_month": resolved_month,
                "fee": fut_fill_info["fee"],
                "tax": fut_fill_info["tax"],
                "fill_quantity": float(fill_qty),
                "fill_price": float(fill_price),
                "position_quantity_before": float(fut_fill_info["position_quantity_before"]),
                "position_quantity_after": float(fut_fill_info["position_quantity"]),
                "initial_margin_reserved": fut_fill_info["initial_margin_reserved"],
                "price_basis": "futures_daily_settlement_prev_session",
                "position_quantity": fut_fill_info["position_quantity"],
                "realized_pnl_delta": fut_fill_info["realized_delta"],
                "risk_status": gate_result["risk_status"],
                "risk_gate_status": gate_result["risk_status"],
                "risk_decision_id": gate_result["decision_id"],
                "decision_id": gate_result["decision_id"],
            }
        else:
            booked_quantity = self._commit_fill(
                str(symbol),
                next_quantity=next_quantity,
                next_cash=next_cash,
                cost_delta=fill_commission + fill_tax,
                execution_price=fill_price,
                price_as_of=(
                    market_price_as_of
                    if is_market
                    else str(order.get("filled_at") or order.get("updated_at") or _iso_now())
                ),
                price_source=market_price_source if is_market else "paper_limit_fill",
                is_market=is_market,
                filled_at=(
                    self._current_clock_iso()
                    if is_market
                    else (
                        str(order.get("filled_at") or order.get("updated_at") or "").strip()
                        or self._current_clock_iso()
                    )
                ),
            )
            fill_metadata = {
                **base_metadata,
                "broker_order_id": order_id,
                "shioaji_trade_id": order_id,
                "instrument_id": resolved_inst_id,
                "kind": "cash_share",
                "multiplier": 1.0,
                "fee": fill_commission,
                "tax": fill_tax,
                "fill_quantity": float(fill_qty),
                "fill_price": float(fill_price),
                "position_quantity_before": float(current_quantity),
                "position_quantity_after": float(
                    booked_quantity if booked_quantity is not None else next_quantity
                ),
                "cash_before": float(current_cash),
                "cash_after": float(self._cash),
                "risk_status": gate_result["risk_status"],
                "risk_gate_status": gate_result["risk_status"],
                "risk_decision_id": gate_result["decision_id"],
                "decision_id": gate_result["decision_id"],
            }
            if partial_clamped:
                fill_metadata["paper_order_partial_clamped"] = True
                fill_metadata["requested_quantity"] = float(requested_quantity)
                fill_metadata["clamped_quantity"] = float(fill_qty)
        if resized_at_submission:
            fill_metadata["resized_at_submission"] = True
            fill_metadata["original_quantity"] = float(requested_quantity)
            fill_metadata["resized_quantity"] = float(fill_qty)
            fill_metadata["resize_reason"] = resize_reason
            fill_metadata["binding_limit"] = resize_reason
        fill_metadata["risk_policy_id"] = gate_result.get("risk_policy_id")
        fill_metadata["risk_policy_version"] = gate_result.get("risk_policy_version")
        fill_metadata["risk_policy_digest"] = gate_result.get("risk_policy_digest")
        compact_fill_ev = self._compact_submission_sizing_evidence(gate_result.get("sizing_evidence"))
        if compact_fill_ev is not None:
            fill_metadata["submission_sizing_evidence"] = compact_fill_ev
        released_res = self._release_current_signal_reservation(clean_sig_id)
        self._record_completed_submission(
            clean_sig_id,
            {
                "status": "filled",
                "order_id": order_id,
                "symbol": str(symbol),
                "instrument_id": resolved_inst_id,
                "side": side,
                "requested_quantity": float(requested_quantity),
                "fill_quantity": float(fill_qty),
                "fill_price": float(fill_price),
                "resized_at_submission": resized_at_submission,
                "resize_reason": resize_reason,
                "submitted_to_broker": True,
                "reservation_released": True,
                "risk_policy_id": gate_result.get("risk_policy_id"),
                "risk_policy_version": gate_result.get("risk_policy_version"),
            },
            extra_ids=((released_res or {}).get("reservation_id"), (released_res or {}).get("signal_id")),
        )
        self._publish(
            "paper_fill_simulated", str(symbol), signed_fill_qty, action,
            broker_submission_status="filled",
            submitted_to_broker=True,
            metadata=fill_metadata,
        )
        log.info("[%s] TW paper fill %s %s %.0f @ %.4f (order=%s)",
                 signal_id, side, resolved_inst_id, fill_qty, fill_price, order_id)

    def _advance_episode_state(
        self, episode_key: str, prev_qty: float, new_qty: float
    ) -> None:
        """Single episode state machine shared by equity and futures fills.

        ``episode_key`` is the holding symbol for equities and the
        ``instrument_id`` for stock futures.
        """
        cand_ep = str(self._current_signal_metadata.get("trade_episode_id") or "").strip() or None
        self._reversal_info = None

        if abs(prev_qty) > 1e-12 and episode_key not in self._active_episodes:
            is_rev = (prev_qty > 0 and new_qty < 0) or (prev_qty < 0 and new_qty > 0)
            new_ep_id = (cand_ep or str(uuid.uuid4())) if is_rev else None
            if is_rev:
                self._active_episodes[episode_key] = new_ep_id
                self._reversal_info = {
                    "old_episode_id": None,
                    "new_episode_id": new_ep_id,
                    "close_qty": -prev_qty,
                    "open_qty": new_qty,
                }
            self._last_fill_episode_id = new_ep_id
        elif abs(new_qty) <= 1e-12:
            self._last_fill_episode_id = self._active_episodes.pop(episode_key, None)
        elif abs(prev_qty) <= 1e-12:
            ep_id = cand_ep or str(uuid.uuid4())
            self._active_episodes[episode_key] = ep_id
            self._last_fill_episode_id = ep_id
        elif (prev_qty > 0 and new_qty > 0) or (prev_qty < 0 and new_qty < 0):
            self._last_fill_episode_id = self._active_episodes.get(episode_key)
        else:
            old_ep_id = self._active_episodes.pop(episode_key, None)
            new_ep_id = cand_ep if cand_ep and cand_ep != old_ep_id else str(uuid.uuid4())
            self._active_episodes[episode_key] = new_ep_id
            self._last_fill_episode_id = new_ep_id
            self._reversal_info = {
                "old_episode_id": old_ep_id,
                "new_episode_id": new_ep_id,
                "close_qty": -prev_qty,
                "open_qty": new_qty,
            }

    def _commit_futures_fill(
        self,
        *,
        symbol: str,
        underlying: str,
        instrument_id: str,
        contract: str | None,
        contract_month: str | None,
        multiplier: float,
        signed_fill_qty: float,
        fill_price: float,
        price_as_of: str,
        price_source: str,
    ) -> dict[str, Any]:
        binding_id = self._resolve_persona_binding_id()
        norm_u = self._normalise_underlying_symbol(underlying, self._current_signal_metadata)
        key = (binding_id, norm_u, instrument_id)
        existing = self._instrument_positions.get(key)
        q_prev = float(existing.get("quantity", 0.0)) if existing else 0.0
        avg_prev = float(existing.get("average_entry_price", 0.0)) if existing else 0.0
        u = float(signed_fill_qty)
        m = float(multiplier)
        p_fill = float(fill_price)

        if abs(q_prev) <= 1e-12 or (q_prev > 0 and u > 0) or (q_prev < 0 and u < 0):
            realized_delta = 0.0
            q_next = q_prev + u
            avg_next = (
                (abs(q_prev) * avg_prev + abs(u) * p_fill) / abs(q_next)
                if abs(q_next) > 1e-12
                else 0.0
            )
        elif abs(u) <= abs(q_prev) + 1e-12:
            closed_c = min(abs(q_prev), abs(u))
            sign_prev = 1.0 if q_prev > 0 else -1.0
            realized_delta = closed_c * m * (p_fill - avg_prev) * sign_prev
            q_next = q_prev + u
            if abs(q_next) <= 1e-12:
                q_next = 0.0
                avg_next = 0.0
            else:
                avg_next = avg_prev
        else:
            closed_c = abs(q_prev)
            sign_prev = 1.0 if q_prev > 0 else -1.0
            realized_delta = closed_c * m * (p_fill - avg_prev) * sign_prev
            q_next = q_prev + u
            avg_next = p_fill

        include_costs = bool(
            self._current_signal_metadata.get(
                "futures_costs_enabled", self._futures_costs_enabled
            )
        )
        broker_fee = float(
            self._current_signal_metadata.get(
                "broker_fee_per_contract_per_side",
                self._broker_fee_per_contract_per_side,
            )
        )
        if include_costs:
            cost_info = compute_open_or_close_cost(
                contract,
                p_fill,
                abs(u),
                multiplier=m,
                underlying=norm_u,
                broker_fee_per_contract_per_side=broker_fee,
            )
            fee = float(cost_info["fee"])
            tax = float(cost_info["tax"])
            cost_delta = float(cost_info["total_cost"])
        else:
            fee = 0.0
            tax = 0.0
            cost_delta = 0.0

        margin_info = self.compute_futures_margin_per_contract(
            contract,
            p_fill,
            multiplier=m,
            underlying=norm_u,
            metadata={**(existing or {}), **self._current_signal_metadata},
        )
        init_reserved = abs(q_next) * margin_info["initial_margin_per_contract"]
        maint_required = abs(q_next) * margin_info["maintenance_margin_per_contract"]
        unrealized_next = (
            q_next * m * (p_fill - avg_next) if abs(q_next) > 1e-12 else 0.0
        )

        pos_record: dict[str, Any] = dict(existing or {})
        pos_record.update(
            {
                "persona_binding_id": binding_id,
                "normalised_underlying": norm_u,
                "instrument_id": instrument_id,
                "symbol": symbol,
                "kind": "stock_future",
                "contract": contract,
                "contract_month": contract_month,
                "quantity": q_next,
                "multiplier": m,
                "average_entry_price": avg_next,
                "mark_price": p_fill,
                "mark_as_of": price_as_of,
                "mark_source": price_source,
                "initial_margin_per_contract": margin_info["initial_margin_per_contract"],
                "maintenance_margin_per_contract": margin_info["maintenance_margin_per_contract"],
                "initial_margin_reserved": init_reserved,
                "maintenance_margin_required": maint_required,
                "unrealized_pnl": unrealized_next,
                "realized_pnl": float(pos_record.get("realized_pnl", 0.0)) + realized_delta,
                "costs": float(pos_record.get("costs", 0.0)) + cost_delta,
                "status": "open" if abs(q_next) > 1e-12 else "closed",
            }
        )
        self._instrument_positions[key] = pos_record
        self._advance_episode_state(instrument_id, q_prev, q_next)
        self._cash = float(self._cash) + realized_delta - cost_delta
        self._realized_pnl += realized_delta
        self._total_costs += cost_delta

        self.SetSecurityPrice(
            instrument_id,
            p_fill,
            as_of=price_as_of,
            source=price_source,
            authoritative=False,
        )
        self._note_turnover(
            self._fill_trade_session(
                is_market=True, price_as_of=price_as_of,
                fallback=self._session_clock() if callable(getattr(self, "_session_clock", None)) else None,
            ),
            abs(u) * m * p_fill,
        )
        self._ledger_fill_history.append(
            {
                "symbol": symbol,
                "underlying": norm_u,
                "instrument_id": instrument_id,
                "quantity": abs(u),
                "multiplier": m,
                "fill_price": p_fill,
                "notional": abs(u) * m * p_fill,
                "trade_date": str(
                    self._current_signal_metadata.get("as_of_trading_day")
                    or self._current_signal_metadata.get("trade_date")
                    or price_as_of
                    or _iso_now()
                )[:10],
                "filled_at": _iso_now(),
            }
        )
        if len(self._ledger_fill_history) > 256:
            self._ledger_fill_history = self._ledger_fill_history[-256:]
        self._record_fill()
        snap = self.assert_ledger_reconciliation()
        if self._margin_call_active and snap["equity"] >= snap["maintenance_margin_required"]:
            self._margin_call_active = False
            self._margin_call_since = None
        self._persist_state()
        return {
            "fee": fee,
            "tax": tax,
            "cost_delta": cost_delta,
            "realized_delta": realized_delta,
            "initial_margin_reserved": init_reserved,
            "maintenance_margin_required": maint_required,
            "position_quantity": q_next,
            "position_quantity_before": q_prev,
        }

    def MarkFuturesSession(  # noqa: N802
        self,
        trade_date: Any,
        settlement_prices: Mapping[str, float] | None = None,
        *,
        holidays: Iterable[Any] | None = None,
        check_maintenance: bool = True,
    ) -> dict[str, Any]:
        """Mark open futures positions at session settlement and evaluate maintenance margin."""
        parsed_day = self._parse_strict_iso_date(trade_date)
        if parsed_day is None:
            raise ValueError(
                f"MarkFuturesSession requires a strict YYYY-MM-DD trade_date (got {trade_date!r})"
            )
        date_str = parsed_day.isoformat()
        hol = tuple(holidays) if holidays is not None else self._active_holidays()

        already_marked_this_session = False
        if self._last_futures_mark_session_date:
            prev_mark_day = self._parse_strict_iso_date(self._last_futures_mark_session_date)
            if prev_mark_day is not None:
                if parsed_day < prev_mark_day:
                    return self.ledger_reconciliation_snapshot()
                if parsed_day == prev_mark_day:
                    already_marked_this_session = True

        prices = dict(settlement_prices or {})
        pending_updates: list[tuple[dict[str, Any], str, float]] = []
        for (b_id, norm_u, inst_id), pos in list(self._instrument_positions.items()):
            if pos.get("kind") != "stock_future":
                continue
            qty = float(pos.get("quantity", 0.0))
            if abs(qty) <= 1e-12 and pos.get("status") != "settlement_pending":
                continue
            contract = str(pos.get("contract") or "")
            month = str(pos.get("contract_month") or "")
            contract_month_key = f"{contract}:{month}" if contract and month else ""
            raw_mark = (
                prices.get(inst_id)
                if inst_id in prices
                else (
                    prices.get(contract_month_key)
                    if contract_month_key and contract_month_key in prices
                    else prices.get(contract)
                )
            )
            if raw_mark is None:
                if abs(qty) > 1e-12:
                    raise ValueError(
                        f"MarkFuturesSession requires a settlement price for open futures contract {inst_id!r}"
                    )
                continue
            mark_val = _finite_float(
                raw_mark,
                field=f"futures settlement price for {inst_id}",
                positive=True,
            )
            pending_updates.append((pos, inst_id, mark_val))

        for pos, inst_id, mark_val in pending_updates:
            self._apply_mark_to_position(
                pos,
                mark_val,
                as_of=date_str,
                source="futures_daily_settlement_prev_session",
            )
            self._security(inst_id).Price = mark_val

        self._last_futures_mark_diagnostic = {
            "status": "marked",
            "trade_date": date_str,
            "reason": None,
            "missing_contracts": {},
            "marked_contracts": {
                inst_id: mark_val for _pos, inst_id, mark_val in pending_updates
            },
        }
        snap = self.assert_ledger_reconciliation()
        if not check_maintenance or already_marked_this_session:
            if check_maintenance:
                self._persist_state()
            return snap

        self._last_futures_mark_session_date = date_str
        req_maint = float(snap["maintenance_margin_required"])
        equity = float(snap["equity"])
        if req_maint > 0 and equity + 1e-9 < req_maint:
            if not self._margin_call_active:
                self._margin_call_active = True
                self._margin_call_since = date_str
                self._publish(
                    "paper_margin_call",
                    "TAIFEX_FUTURES",
                    0.0,
                    "margin_call",
                    broker_submission_status="not_submitted_margin_call",
                    submitted_to_broker=False,
                    metadata={
                        "trade_date": date_str,
                        "equity": equity,
                        "maintenance_margin_required": req_maint,
                        "initial_margin_reserved": float(snap["margin_reserved"]),
                        "shortfall": req_maint - equity,
                        "decision_status": "no_order",
                        "order_status": "not_submitted",
                        "risk_status": "skipped",
                    },
                )
            else:
                call_since_day = self._parse_strict_iso_date(self._margin_call_since)
                is_next_trading_session = (
                    call_since_day is not None
                    and parsed_day > call_since_day
                    and is_trading_day(parsed_day, hol)
                )
                if is_next_trading_session:
                    # Persistent maintenance breach at the next full trading session mark -> force-close
                    for key, pos in list(self._instrument_positions.items()):
                        if pos.get("kind") != "stock_future":
                            continue
                        qty = float(pos.get("quantity", 0.0))
                        if abs(qty) <= 1e-12:
                            continue
                        m = float(pos.get("multiplier", 1.0))
                        p_liq = float(pos.get("mark_price", 0.0))
                        avg_entry = float(pos.get("average_entry_price", p_liq))
                        realized_delta = qty * m * (p_liq - avg_entry)
                        if self._futures_costs_enabled:
                            c_info = compute_open_or_close_cost(
                                pos.get("contract"),
                                p_liq,
                                abs(qty),
                                multiplier=m,
                                underlying=pos.get("normalised_underlying"),
                                broker_fee_per_contract_per_side=self._broker_fee_per_contract_per_side,
                            )
                            fee = float(c_info["fee"])
                            tax = float(c_info["tax"])
                            cost_delta = float(c_info["total_cost"])
                        else:
                            fee = 0.0
                            tax = 0.0
                            cost_delta = 0.0
                        pos["quantity"] = 0.0
                        pos["average_entry_price"] = 0.0
                        pos["unrealized_pnl"] = 0.0
                        pos["initial_margin_reserved"] = 0.0
                        pos["maintenance_margin_required"] = 0.0
                        pos["realized_pnl"] = float(pos.get("realized_pnl", 0.0)) + realized_delta
                        pos["costs"] = float(pos.get("costs", 0.0)) + cost_delta
                        pos["status"] = "closed"
                        self._active_episodes.pop(str(pos["instrument_id"]), None)
                        self._cash = float(self._cash) + realized_delta - cost_delta
                        self._realized_pnl += realized_delta
                        self._total_costs += cost_delta
                        self._security(str(pos["instrument_id"])).Price = p_liq
                        self._publish(
                            "paper_forced_liquidation",
                            str(pos.get("symbol") or pos["instrument_id"]),
                            0.0,
                            "forced_liquidation",
                            broker_submission_status="not_submitted_forced_liquidation",
                            submitted_to_broker=False,
                            metadata={
                                "trade_date": date_str,
                                "instrument_id": pos["instrument_id"],
                                "kind": "stock_future",
                                "contract": pos.get("contract"),
                                "contract_month": pos.get("contract_month"),
                                "multiplier": m,
                                "liquidated_quantity": -qty,
                                "liquidation_price": p_liq,
                                "realized_pnl": realized_delta,
                                "fee": fee,
                                "tax": tax,
                                "equity_before_liquidation": equity,
                                "maintenance_margin_required": req_maint,
                                "reason": "persistent_maintenance_margin_breach",
                                "decision_status": "no_order",
                                "order_status": "not_submitted",
                                "risk_status": "skipped",
                            },
                        )
                    self._margin_call_active = False
                    self._margin_call_since = None
                    snap = self.assert_ledger_reconciliation()
        elif self._margin_call_active and equity + 1e-9 >= req_maint:
            self._margin_call_active = False
            self._margin_call_since = None

        self._persist_state()
        return self.ledger_reconciliation_snapshot()

    def mark_futures_session(
        self,
        trade_date: Any,
        settlement_prices: Mapping[str, float] | None = None,
        *,
        holidays: Iterable[Any] | None = None,
        check_maintenance: bool = True,
    ) -> dict[str, Any]:
        return self.MarkFuturesSession(
            trade_date,
            settlement_prices,
            holidays=holidays,
            check_maintenance=check_maintenance,
        )

    def SettleExpiringFutures(  # noqa: N802
        self,
        trade_date: Any,
        final_settlement_source: Any = None,
        *,
        holidays: Iterable[Any] | None = None,
        partition_horizon: Any = None,
    ) -> list[dict[str, Any]]:
        """Cash-settle open futures contracts whose ``last_trading_day <= trade_date``.

        ``trade_date`` is the session being processed. ``partition_horizon`` is
        the newest dataset partition date that may be read (the decision day):
        the final settlement of session S lands in a later partition, so a
        horizon capped at S would never see it.
        """
        parsed_day = self._parse_strict_iso_date(trade_date)
        if parsed_day is None:
            raise ValueError(
                f"SettleExpiringFutures requires a strict YYYY-MM-DD trade_date (got {trade_date!r})"
            )
        hol = tuple(holidays) if holidays is not None else self._active_holidays()
        horizon_day = (
            self._parse_strict_iso_date(partition_horizon)
            if partition_horizon is not None
            else None
        )
        if horizon_day is not None and horizon_day < parsed_day:
            horizon_day = parsed_day
        outcomes: list[dict[str, Any]] = []
        state_mutated = False
        for (b_id, _norm_u, inst_id), pos in list(self._instrument_positions.items()):
            if pos.get("kind") != "stock_future":
                continue
            month = str(pos.get("contract_month") or "").strip()
            contract = str(pos.get("contract") or "").strip()
            if not month or not contract:
                continue
            settle_key = f"{b_id}:{inst_id}:{month}"
            if settle_key in self._settled_futures_contracts:
                continue
            qty = float(pos.get("quantity", 0.0))
            if abs(qty) <= 1e-12 and pos.get("status") != "settlement_pending":
                continue
            ltd = last_trading_day(month, hol)
            if parsed_day < ltd:
                continue
            lookup = lookup_final_settlement_price(
                contract,
                month,
                final_settlement_source,
                settlement_day=ltd,
                as_of_trading_day=horizon_day or parsed_day,
            )
            if lookup is None:
                pos["status"] = "settlement_pending"
                state_mutated = True
                outcomes.append(
                    {
                        "instrument_id": pos["instrument_id"],
                        "contract": contract,
                        "contract_month": month,
                        "status": "settlement_pending",
                        "last_trading_day": ltd.isoformat(),
                    }
                )
                continue

            p_final = float(lookup["final_settlement_price"])
            m = float(pos.get("multiplier", 1.0))
            avg_entry = float(pos.get("average_entry_price", p_final))
            realized_delta = qty * m * (p_final - avg_entry)
            if self._futures_costs_enabled:
                s_cost = compute_settlement_cost(
                    contract,
                    p_final,
                    abs(qty),
                    multiplier=m,
                    underlying=pos.get("normalised_underlying"),
                    broker_fee_per_contract_per_side=self._broker_fee_per_contract_per_side,
                )
                settlement_fee = float(s_cost["settlement_fee"])
                fee = float(s_cost["fee"])
                tax = float(s_cost["tax"])
                cost_delta = float(s_cost["total_cost"])
            else:
                settlement_fee = 0.0
                fee = 0.0
                tax = 0.0
                cost_delta = 0.0

            pos["quantity"] = 0.0
            pos["average_entry_price"] = 0.0
            pos["mark_price"] = p_final
            pos["unrealized_pnl"] = 0.0
            pos["initial_margin_reserved"] = 0.0
            pos["maintenance_margin_required"] = 0.0
            pos["realized_pnl"] = float(pos.get("realized_pnl", 0.0)) + realized_delta
            pos["costs"] = float(pos.get("costs", 0.0)) + cost_delta
            pos["status"] = "closed"
            self._active_episodes.pop(str(pos["instrument_id"]), None)

            self._cash = float(self._cash) + realized_delta - cost_delta
            self._realized_pnl += realized_delta
            self._total_costs += cost_delta
            sym_for_event = str(pos.get("symbol") or pos["instrument_id"])
            self._security(str(pos["instrument_id"])).Price = p_final
            self._settled_futures_contracts.add(settle_key)
            state_mutated = True
            self.assert_ledger_reconciliation()

            settled_meta = {
                "instrument_id": pos["instrument_id"],
                "kind": "stock_future",
                "contract": contract,
                "contract_month": month,
                "multiplier": m,
                "settled_quantity": qty,
                "final_settlement_price": p_final,
                "settlement_day": ltd.isoformat(),
                "realized_pnl": realized_delta,
                "settlement_fee": settlement_fee,
                "fee": fee,
                "tax": tax,
                "price_basis": "FinalSettlementPriceSSF",
                "decision_status": "no_order",
                "order_status": "not_submitted",
                "risk_status": "skipped",
            }
            self._publish(
                "paper_futures_settled",
                sym_for_event,
                0.0,
                "futures_expiry_settled",
                broker_submission_status="not_submitted_expiry_settlement",
                submitted_to_broker=False,
                metadata=settled_meta,
            )
            outcomes.append(
                {
                    **settled_meta,
                    "status": "settled",
                }
            )
        if state_mutated:
            self._persist_state()
        return outcomes

    def settle_expiring_futures(
        self,
        trade_date: Any,
        final_settlement_source: Any = None,
        *,
        holidays: Iterable[Any] | None = None,
    ) -> list[dict[str, Any]]:
        return self.SettleExpiringFutures(
            trade_date,
            final_settlement_source,
            holidays=holidays,
        )

    def _record_corporate_action_refusal(self, entry: Mapping[str, Any]) -> bool:
        key = (
            str(entry.get("action_id") or ""),
            str(entry.get("instrument_id") or entry.get("symbol") or ""),
            str(entry.get("reason") or ""),
        )
        for existing in self._corporate_action_refusals:
            existing_key = (
                str(existing.get("action_id") or ""),
                str(existing.get("instrument_id") or existing.get("symbol") or ""),
                str(existing.get("reason") or ""),
            )
            if existing_key == key:
                return False
        self._corporate_action_refusals.append(dict(entry))
        if len(self._corporate_action_refusals) > 256:
            self._corporate_action_refusals = self._corporate_action_refusals[-256:]
        return True

    def _held_corporate_action_symbols(self) -> list[str]:
        """Distinct Taiwan symbols for currently held cash_share and non-cash_share positions."""
        symbols: set[str] = set()
        for sym, holding in self.Portfolio.items():
            if abs(float(holding.Quantity)) > 1e-12:
                mapped = taiwan_corporate_action_symbol(sym)
                if mapped:
                    symbols.add(mapped)
        for pos in self._instrument_positions.values():
            if abs(float(pos.get("quantity", 0.0))) <= 1e-12:
                continue
            for candidate in (pos.get("symbol"), pos.get("normalised_underlying")):
                mapped = taiwan_corporate_action_symbol(candidate)
                if mapped:
                    symbols.add(mapped)
                    break
        return sorted(symbols)

    def _current_clock_iso(self) -> str:
        clock = getattr(self, "_session_clock", None)
        if callable(clock):
            now_dt = clock()
            if isinstance(now_dt, datetime):
                if now_dt.tzinfo is None:
                    now_dt = now_dt.replace(tzinfo=timezone.utc)
                return (
                    now_dt.astimezone(timezone.utc)
                    .replace(microsecond=0)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
        return _iso_now()

    @staticmethod
    def _taiwan_session_date(value: Any) -> str | None:
        if isinstance(value, datetime):
            dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
            return (dt.astimezone(timezone.utc) + timedelta(hours=8)).date().isoformat()
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if len(text) == 10:
                try:
                    return date.fromisoformat(text).isoformat()
                except ValueError:
                    return None
            dt = _parse_iso_utc(text)
            if dt is not None:
                return (dt + timedelta(hours=8)).date().isoformat()
        return None

    @classmethod
    def _fill_trade_session(
        cls,
        *,
        is_market: bool,
        price_as_of: Any = None,
        filled_at: Any = None,
        fallback: Any = None,
    ) -> str | None:
        """Taiwan date a fill belongs to: the one rule for live, broker and replay.

        A market fill belongs to the date of the price it executed at; a limit
        fill belongs to the date of its fill time. The other value, then
        ``fallback`` (the clock), is used only when the preferred one is missing.
        """
        order = (price_as_of, filled_at) if is_market else (filled_at, price_as_of)
        for value in (*order, fallback):
            session = cls._taiwan_session_date(value)
            if session:
                return session
        return None

    def _applied_unit_ratio(
        self, symbol: str, fill_session: str | None
    ) -> tuple[Fraction, float, float | None]:
        """Share ratio, price factor and reference price of applied actions with ex-date after ``fill_session``."""
        ratio, price_factor, ref = Fraction(1), 1.0, None
        if not fill_session:
            return ratio, price_factor, ref
        for unit in self._applied_corporate_action_units:
            eff = str(unit.get("effective_date") or "")
            if eff <= fill_session or not symbol_matches_corporate_action(symbol, unit):
                continue
            if float(unit.get("capital_return") or 0.0):
                raise ValueError("paper_fill_before_applied_capital_return_unsupported")
            ratio *= Fraction(int(unit["quantity_factor_numerator"]), int(unit["quantity_factor_denominator"]))
            price_factor *= float(unit["price_factor"])
            ref = float(unit.get("reference_price") or 0.0)
        return ratio, price_factor, ref

    def _holding_in_fill_units(
        self, symbol: str, quantity: float, *, is_market: bool,
        price_as_of: Any = None, filled_at: Any = None,
    ) -> tuple[float, bool]:
        """``quantity`` (book units) expressed in the units of the fill's trade session."""
        session = self._fill_trade_session(
            is_market=is_market, price_as_of=price_as_of, filled_at=filled_at,
            fallback=self._session_clock() if callable(getattr(self, "_session_clock", None)) else None,
        )
        ratio = self._applied_unit_ratio(symbol, session)[0]
        pre = self._late_fill_pre_frame(self._resolve_holding_symbol(symbol), session, float(quantity))
        if pre is not None:
            return float(pre[1]), True
        return float(quantity) / float(ratio), ratio != 1

    def _late_fill_pre_frame(
        self, holding_symbol: str, fill_session: str | None, book_quantity: float
    ) -> tuple[dict[str, Any], float] | None:
        """``(unit, pre_action_quantity)`` when exactly one applied action is after ``fill_session``.

        The recorded pre-action quantity keeps the whole-share remainder the
        action dropped, so a late fill can be re-derived as if booked first.
        None when several actions apply, a held post-ex fill is mixed in, or
        the recorded quantity does not match the book.
        """
        if not fill_session:
            return None
        units = [
            u for u in self._applied_corporate_action_units
            if str(u.get("effective_date") or "") > fill_session
            and symbol_matches_corporate_action(holding_symbol, u)
        ]
        if len(units) != 1 or float(units[0].get("capital_return") or 0.0):
            return None
        unit = units[0]
        pre_map = unit.get("pre_quantities")
        pre_key = f"eq:{self._normalise_underlying_symbol(holding_symbol, self._current_signal_metadata)}"
        pre_q = pre_map.get(pre_key) if isinstance(pre_map, Mapping) else None
        ratio = Fraction(int(unit["quantity_factor_numerator"]), int(unit["quantity_factor_denominator"]))
        if pre_q is None:
            pre_q = float(book_quantity) / float(ratio)
            if abs(pre_q - round(pre_q)) > 1e-9:
                return None
        pre_q = float(pre_q)
        _e, whole, _r = compute_corporate_action_quantity(pre_q, ratio)
        if not math.isclose(whole, float(book_quantity), rel_tol=0.0, abs_tol=1e-9):
            return None
        return unit, pre_q

    def _find_cash_share_position(self, holding_symbol: str) -> tuple[tuple[str, str, str], dict[str, Any] | None]:
        binding_id = self._resolve_persona_binding_id()
        norm_u = self._normalise_underlying_symbol(holding_symbol)
        eq_inst_id = f"eq:{norm_u}"
        eq_key = (binding_id, norm_u, eq_inst_id)
        eq_pos = self._instrument_positions.get(eq_key)
        if eq_pos is None:
            for existing_key, existing_pos in list(self._instrument_positions.items()):
                if (
                    existing_pos.get("kind") == "cash_share"
                    and existing_pos.get("normalised_underlying") == norm_u
                    and abs(float(existing_pos.get("quantity", 0.0))) > 1e-12
                ):
                    return existing_key, existing_pos
        return eq_key, eq_pos

    def _held_corporate_action_entitlements(self) -> dict[str, str | None]:
        """Return currently held Taiwan symbols mapped to their earliest open session."""
        entitlements: dict[str, str | None] = {}

        def _merge(mapped_sym: str, opened: str | None) -> None:
            if mapped_sym not in entitlements:
                entitlements[mapped_sym] = opened
                return
            existing = entitlements[mapped_sym]
            if existing is None or opened is None:
                entitlements[mapped_sym] = None
            else:
                entitlements[mapped_sym] = min(existing, opened)

        for sym, holding in self.Portfolio.items():
            if abs(float(holding.Quantity)) <= 1e-12:
                continue
            mapped = taiwan_corporate_action_symbol(sym)
            if not mapped:
                continue
            resolved = self._resolve_holding_symbol(sym)
            _key, eq_pos = self._find_cash_share_position(resolved)
            opened = self._taiwan_session_date(eq_pos.get("opened_session")) if eq_pos else None
            _merge(mapped, opened)

        for pos in self._instrument_positions.values():
            if abs(float(pos.get("quantity", 0.0))) <= 1e-12:
                continue
            for candidate in (pos.get("symbol"), pos.get("normalised_underlying")):
                mapped = taiwan_corporate_action_symbol(candidate)
                if mapped:
                    opened = self._taiwan_session_date(pos.get("opened_session"))
                    _merge(mapped, opened)
                    break
        return entitlements

    def ApplyCorporateAction(  # noqa: N802
        self,
        action: Mapping[str, Any],
        *,
        as_of_session: str | None = None,
        applied_at: str | None = None,
        emit_event: bool = True,
    ) -> dict[str, Any]:
        """Apply one official Taiwan corporate action to held cash_share positions.

        Idempotent per ``action_id``; skips ``cash_dividend``; enforces the
        ex-date entitlement boundary so positions acquired on or after
        ``effective_date`` are never adjusted by historical actions; refuses
        malformed rows, mixed pre/post-ex-date positions, or non-``cash_share``
        positions (e.g. stock futures) with a named reason while leaving the
        account unchanged.
        """
        action_id_val = str(action.get("action_id") or "").strip() if isinstance(action, Mapping) else ""
        action_type = str(action.get("action_type") or "").strip() if isinstance(action, Mapping) else ""
        effective_date = str(action.get("effective_date") or "").strip() if isinstance(action, Mapping) else ""
        if action_type == "cash_dividend":
            return {
                "status": "skipped",
                "reason": "cash_dividend_not_adjusted",
                "action_id": action_id_val,
            }
        if action_id_val and action_id_val in self._applied_corporate_action_ids:
            return {
                "status": "already_applied",
                "action_id": action_id_val,
            }
        if as_of_session is not None and effective_date:
            try:
                if date.fromisoformat(effective_date) > date.fromisoformat(str(as_of_session)[:10]):
                    return {
                        "status": "not_yet_effective",
                        "action_id": action_id_val,
                    }
            except ValueError:
                pass

        effective_session = self._taiwan_session_date(effective_date)
        account_first_session = self._taiwan_session_date(self._first_fill_at)
        account_last_session = self._taiwan_session_date(self._last_fill_at)

        def _entitlement_state(pos: Mapping[str, Any] | None) -> str:
            if not effective_session:
                return "entitled"
            opened = self._taiwan_session_date(pos.get("opened_session")) if pos else None
            last_fill = self._taiwan_session_date(pos.get("last_fill_session")) if pos else None
            if opened is not None:
                if opened >= effective_session:
                    return "not_entitled"
                if last_fill is not None and last_fill >= effective_session:
                    return "post_ex_date_fill_preceded"
                if last_fill is None:
                    if account_last_session is not None and account_last_session < effective_session:
                        return "entitled"
                    return "entitlement_unknown"
                return "entitled"
            # Legacy position without per-symbol opened_session/last_fill_session:
            # only account-wide bounds can prove entitlement without verified fills.
            if account_first_session is not None and account_first_session >= effective_session:
                return "not_entitled"
            if (
                account_first_session is not None
                and account_last_session is not None
                and account_last_session < effective_session
            ):
                return "entitled"
            return "entitlement_unknown"

        # Locate open positions matching this corporate action's (symbol, venue).
        non_cash_matches: list[dict[str, Any]] = []
        not_entitled_count = 0
        for pos in self._instrument_positions.values():
            qty = float(pos.get("quantity", 0.0))
            if abs(qty) <= 1e-12:
                continue
            kind = str(pos.get("kind") or "cash_share")
            if kind == "cash_share":
                continue
            if symbol_matches_corporate_action(pos.get("symbol"), action) or symbol_matches_corporate_action(
                pos.get("normalised_underlying"), action
            ):
                if _entitlement_state(pos) == "not_entitled":
                    not_entitled_count += 1
                    continue
                non_cash_matches.append(pos)

        cash_symbols: list[str] = []
        mixed_post_ex_refusals: list[dict[str, Any]] = []
        entitlement_unknown_refusals: list[dict[str, Any]] = []
        seen_resolved: set[str] = set()
        for sym, holding in sorted(self.Portfolio.items()):
            if abs(float(holding.Quantity)) <= 1e-12:
                continue
            if not symbol_matches_corporate_action(sym, action):
                continue
            resolved = self._resolve_holding_symbol(sym)
            if resolved in seen_resolved:
                continue
            seen_resolved.add(resolved)
            _eq_key, eq_pos = self._find_cash_share_position(resolved)
            entitlement = _entitlement_state(eq_pos)
            if entitlement == "not_entitled":
                not_entitled_count += 1
                continue
            if entitlement == "entitlement_unknown":
                entitlement_unknown_refusals.append(
                    {
                        "action_id": action_id_val,
                        "symbol": resolved,
                        "instrument_id": str((eq_pos or {}).get("instrument_id") or f"eq:{self._normalise_underlying_symbol(resolved)}"),
                        "kind": "cash_share",
                        "action_type": action_type,
                        "effective_date": effective_date,
                        "opened_session": (eq_pos or {}).get("opened_session"),
                        "last_fill_session": (eq_pos or {}).get("last_fill_session"),
                        "account_first_session": account_first_session,
                        "account_last_session": account_last_session,
                        "reason": "corporate_action_legacy_position_entitlement_unknown",
                        "detail": (
                            f"Refused corporate action {action_id_val or '<missing>'} on {resolved}: "
                            "legacy position lacks per-symbol opened_session/last_fill_session across ex-date; "
                            "recover per-symbol entitlement from verified fills before adjusting"
                        ),
                    }
                )
                continue
            if entitlement == "post_ex_date_fill_preceded":
                mixed_post_ex_refusals.append(
                    {
                        "action_id": action_id_val,
                        "symbol": resolved,
                        "instrument_id": str((eq_pos or {}).get("instrument_id") or f"eq:{self._normalise_underlying_symbol(resolved)}"),
                        "kind": "cash_share",
                        "action_type": action_type,
                        "effective_date": effective_date,
                        "opened_session": (eq_pos or {}).get("opened_session"),
                        "last_fill_session": (eq_pos or {}).get("last_fill_session"),
                        "reason": "corporate_action_post_ex_date_fill_preceded_adjustment",
                        "detail": (
                            f"Refused corporate action {action_id_val or '<missing>'} on {resolved}: "
                            "position already received a fill on or after effective_date before adjustment"
                        ),
                    }
                )
                continue
            cash_symbols.append(resolved)

        if (
            not cash_symbols
            and not non_cash_matches
            and not mixed_post_ex_refusals
            and not entitlement_unknown_refusals
        ):
            if not_entitled_count > 0:
                return {
                    "status": "not_entitled",
                    "reason": "corporate_action_position_acquired_on_or_after_ex_date",
                    "action_id": action_id_val,
                }
            return {
                "status": "no_position",
                "action_id": action_id_val,
            }

        non_cash_refusals: list[dict[str, Any]] = []
        refusal_mutated = False
        for pos in non_cash_matches:
            refusal = {
                "action_id": action_id_val,
                "symbol": str(pos.get("symbol") or pos.get("instrument_id") or ""),
                "instrument_id": str(pos.get("instrument_id") or ""),
                "kind": str(pos.get("kind") or "unknown"),
                "action_type": action_type,
                "effective_date": effective_date,
                "reason": "corporate_action_non_cash_share_unsupported",
                "detail": "Only cash_share positions are adjusted; TAIFEX adjusted contracts and non-cash_share positions are out of scope",
            }
            non_cash_refusals.append(refusal)
            if self._record_corporate_action_refusal(refusal):
                refusal_mutated = True

        if entitlement_unknown_refusals:
            for refusal in entitlement_unknown_refusals:
                if self._record_corporate_action_refusal(refusal):
                    refusal_mutated = True
            for refusal in mixed_post_ex_refusals:
                if self._record_corporate_action_refusal(refusal):
                    refusal_mutated = True
            if refusal_mutated:
                self._persist_state()
            return {
                "status": "refused",
                "reason": "corporate_action_legacy_position_entitlement_unknown",
                "action_id": action_id_val,
                "refusals": [
                    *entitlement_unknown_refusals,
                    *mixed_post_ex_refusals,
                    *non_cash_refusals,
                ],
            }

        if mixed_post_ex_refusals:
            for refusal in mixed_post_ex_refusals:
                if self._record_corporate_action_refusal(refusal):
                    refusal_mutated = True
            if refusal_mutated:
                self._persist_state()
            return {
                "status": "refused",
                "reason": "corporate_action_post_ex_date_fill_preceded_adjustment",
                "action_id": action_id_val,
                "refusals": [*mixed_post_ex_refusals, *non_cash_refusals],
            }

        if not cash_symbols:
            if refusal_mutated:
                self._persist_state()
            return {
                "status": "refused",
                "reason": "corporate_action_non_cash_share_unsupported",
                "action_id": action_id_val,
                "refusals": non_cash_refusals,
            }

        validated, err_reason = validate_corporate_action_row(action)
        if validated is None:
            refusal = {
                "action_id": action_id_val,
                "symbol": str(action.get("symbol") or "") if isinstance(action, Mapping) else "",
                "instrument_id": f"eq:{str(action.get('symbol') or '').strip().upper()}" if isinstance(action, Mapping) else "",
                "kind": "cash_share",
                "action_type": action_type,
                "effective_date": effective_date,
                "reason": err_reason or "corporate_action_invalid_identity",
                "detail": f"Refused corporate action {action_id_val or '<missing>'}: {err_reason}",
            }
            if self._record_corporate_action_refusal(refusal) or refusal_mutated:
                self._persist_state()
            return {
                "status": "refused",
                "reason": err_reason or "corporate_action_invalid_identity",
                "action_id": action_id_val,
                "refusals": [refusal, *non_cash_refusals],
            }

        self.resolve_starting_cash()
        event_created_at = str(applied_at or _iso_now())
        checkpoint = {
            "portfolio": {sym: float(h.Quantity) for sym, h in self.Portfolio.items()},
            "securities": {
                sym: (
                    float(sec.Price),
                    sec.MarkAsOf,
                    sec.MarkSource,
                    bool(sec.MarkAuthoritative),
                )
                for sym, sec in self.Securities.items()
            },
            "cash": float(self._cash),
            "realized_pnl": float(self._realized_pnl),
            "injected_equity_capital": float(self._injected_equity_capital),
            "active_episodes": dict(self._active_episodes),
            "last_fill_episode_id": self._last_fill_episode_id,
            "reversal_info": self._reversal_info,
            "instrument_positions": {k: dict(v) for k, v in self._instrument_positions.items()},
            "applied_ids": list(self._applied_corporate_action_ids),
            "applied_units": list(self._applied_corporate_action_units),
            "pending_fill_publications": list(self._pending_fill_publications),
        }

        adjusted_records: list[dict[str, Any]] = []
        prepared_publications: list[tuple[dict[str, Any], dict[str, Any], "OrderEvent"]] = []
        try:
            binding_id = self._resolve_persona_binding_id()
            for holding_symbol in cash_symbols:
                holding = self._holding(holding_symbol)
                tw_key = self._taiwan_underlying_key(holding_symbol)
                alias_symbols = [
                    sym
                    for sym, h in self.Portfolio.items()
                    if sym != holding_symbol
                    and tw_key is not None
                    and self._taiwan_underlying_key(sym) == tw_key
                ]
                q0 = float(holding.Quantity) + sum(
                    float(self.Portfolio[s].Quantity) for s in alias_symbols
                )
                if abs(q0) <= 1e-12:
                    continue
                holding_sec = self._security(holding_symbol)
                p0 = float(holding_sec.Price)
                norm_u = self._normalise_underlying_symbol(holding_symbol)
                eq_inst_id = f"eq:{norm_u}"
                eq_key = (binding_id, norm_u, eq_inst_id)
                eq_pos = self._instrument_positions.get(eq_key)
                if eq_pos is None:
                    for existing_key, existing_pos in list(self._instrument_positions.items()):
                        if (
                            existing_pos.get("kind") == "cash_share"
                            and existing_pos.get("normalised_underlying") == norm_u
                            and abs(float(existing_pos.get("quantity", 0.0))) > 1e-12
                        ):
                            eq_key = existing_key
                            eq_pos = existing_pos
                            break
                if eq_pos is None:
                    eq_pos = {
                        "persona_binding_id": binding_id,
                        "normalised_underlying": norm_u,
                        "instrument_id": eq_inst_id,
                        "symbol": holding_symbol,
                        "kind": "cash_share",
                        "contract": None,
                        "contract_month": None,
                        "quantity": q0,
                        "multiplier": 1.0,
                        "average_entry_price": p0,
                        "mark_price": p0,
                        "initial_margin_reserved": 0.0,
                        "maintenance_margin_required": 0.0,
                        "unrealized_pnl": 0.0,
                        "realized_pnl": 0.0,
                        "costs": 0.0,
                        "status": "open",
                    }
                    self._instrument_positions[eq_key] = eq_pos
                c0 = float(eq_pos.get("average_entry_price") or p0)
                if not math.isfinite(p0) or p0 <= 0.0:
                    p0 = float(eq_pos.get("mark_price") or c0)
                calc = compute_corporate_action_adjustment(q0, c0, p0, validated)
                q1 = calc["quantity_after"]
                c1 = calc["average_entry_price_after"]
                p1 = calc["execution_price_after"]
                cash_delta = calc["cash_delta"]
                realized_delta = calc["realized_pnl_delta"]

                self._advance_episode_state(holding_symbol, q0, q1)
                for alias_sym in alias_symbols:
                    self.Portfolio[alias_sym].Quantity = 0.0
                holding.Quantity = q1
                self._cash += cash_delta
                self._realized_pnl += realized_delta

                eq_record = dict(eq_pos)
                eq_record.update(
                    {
                        "quantity": q1,
                        "average_entry_price": c1,
                        "mark_price": p1,
                        "mark_as_of": event_created_at,
                        "mark_source": f"corporate_action:{validated['action_id']}",
                        "realized_pnl": float(eq_record.get("realized_pnl", 0.0)) + realized_delta,
                        "status": "open" if abs(q1) > 1e-12 else "closed",
                    }
                )
                self._instrument_positions[eq_key] = eq_record

                self.SetSecurityPrice(
                    holding_symbol,
                    p1,
                    as_of=event_created_at,
                    source=f"corporate_action:{validated['action_id']}",
                    authoritative=False,
                )
                for alias_sym in alias_symbols:
                    if alias_sym in self.Securities:
                        self.SetSecurityPrice(
                            alias_sym,
                            p1,
                            as_of=event_created_at,
                            source=f"corporate_action:{validated['action_id']}",
                            authoritative=False,
                        )

                adjusted_records.append(
                    {
                        "symbol": holding_symbol,
                        "instrument_id": eq_record["instrument_id"],
                        "kind": "cash_share",
                        **validated,
                        **calc,
                        "ledger_cash": float(self._cash),
                        "ledger_fill_count": int(self._fill_count),
                    }
                )

            self._applied_corporate_action_ids.append(validated["action_id"])
            self._applied_corporate_action_units = [
                *self._applied_corporate_action_units,
                {
                    "action_id": validated["action_id"],
                    "symbol": validated["symbol"],
                    "venue": validated["venue"],
                    "effective_date": validated["effective_date"],
                    "quantity_factor_numerator": validated["quantity_factor_numerator"],
                    "quantity_factor_denominator": validated["quantity_factor_denominator"],
                    "price_factor": validated["price_factor"],
                    "reference_price": validated.get("reference_price"),
                    "capital_return": validated.get("capital_return") or 0.0,
                    "pre_quantities": {
                        str(rec["instrument_id"]): float(rec["quantity_before"]) for rec in adjusted_records
                    },
                },
            ][-_APPLIED_CORPORATE_ACTION_UNITS_CAP:]
            self.assert_ledger_reconciliation()
            account_scope = (
                json.dumps(self._paper_account, sort_keys=True)
                if self._paper_account
                else str(self._performance_binding_id or "default")
            )
            for rec in adjusted_records:
                det_event_id = str(
                    uuid.uuid5(
                        _LIFECYCLE_UUID_NAMESPACE,
                        f"{CORPORATE_ACTION_ADJUSTED_EVENT_TYPE}:{account_scope}:{validated['action_id']}:{rec['symbol']}",
                    )
                )
                rec["event_id"] = det_event_id
                if emit_event:
                    event_meta = {
                        **rec,
                        "ledger_committed": True,
                        "applied_corporate_action_ids": list(self._applied_corporate_action_ids),
                        "decision_status": "no_order",
                        "order_status": "not_submitted",
                        "risk_status": "skipped",
                    }
                    if self._paper_account is not None:
                        event_meta["paper_account"] = dict(self._paper_account)
                        event_meta["ledger_initial_cash"] = float(self._initial_cash)
                    if non_cash_refusals:
                        event_meta["non_cash_refusals"] = list(non_cash_refusals)
                    order_event = self._build_order_event(
                        CORPORATE_ACTION_ADJUSTED_EVENT_TYPE,
                        rec["symbol"],
                        rec["quantity_after"],
                        "corporate_action_adjusted",
                        broker_submission_status="not_submitted_corporate_action",
                        submitted_to_broker=False,
                        metadata=event_meta,
                        event_id=det_event_id,
                        created_at=event_created_at,
                    )
                    prepared_publications.append((rec, event_meta, order_event))
            if emit_event and self._durable_fill_publication and prepared_publications:
                existing_pending_ids = {
                    str(item.get("event_id"))
                    for item in self._pending_fill_publications
                    if isinstance(item, Mapping) and item.get("event_id") is not None
                }
                new_pending_records: list[dict[str, Any]] = []
                for _rec, _event_meta, order_event in prepared_publications:
                    if order_event.event_id in existing_pending_ids:
                        continue
                    record = json.loads(json.dumps(order_event.to_dict(), allow_nan=False))
                    new_pending_records.append(record)
                    existing_pending_ids.add(order_event.event_id)
                if new_pending_records:
                    self._pending_fill_publications = [
                        *self._pending_fill_publications,
                        *new_pending_records,
                    ]
            if not self._persist_state():
                raise RuntimeError(
                    f"paper corporate action persistence failed: {self._state_error or 'unknown persistence error'}"
                )
        except BaseException:
            self.Portfolio = {sym: _Holding(qty) for sym, qty in checkpoint["portfolio"].items()}
            self.Securities = {}
            for sym, (px, as_of, src, auth) in checkpoint["securities"].items():
                sec = _Security(price=px)
                sec.MarkAsOf = as_of
                sec.MarkSource = src
                sec.MarkAuthoritative = auth
                self.Securities[sym] = sec
            self._cash = checkpoint["cash"]
            self._realized_pnl = checkpoint["realized_pnl"]
            self._injected_equity_capital = checkpoint["injected_equity_capital"]
            self._active_episodes = dict(checkpoint["active_episodes"])
            self._last_fill_episode_id = checkpoint["last_fill_episode_id"]
            self._reversal_info = checkpoint["reversal_info"]
            self._instrument_positions = checkpoint["instrument_positions"]
            self._applied_corporate_action_ids = checkpoint["applied_ids"]
            self._applied_corporate_action_units = checkpoint["applied_units"]
            self._pending_fill_publications = list(checkpoint["pending_fill_publications"])
            raise

        for rec, event_meta, order_event in prepared_publications:
            self._publish(
                CORPORATE_ACTION_ADJUSTED_EVENT_TYPE,
                rec["symbol"],
                rec["quantity_after"],
                "corporate_action_adjusted",
                broker_submission_status="not_submitted_corporate_action",
                submitted_to_broker=False,
                metadata=event_meta,
                event_id=order_event.event_id,
                created_at=event_created_at,
                prebuilt_event=order_event,
                already_staged=self._durable_fill_publication,
            )

        return {
            "status": "applied",
            "action_id": validated["action_id"],
            "adjustments": adjusted_records,
            "refusals": non_cash_refusals,
        }

    def ApplyCorporateActions(  # noqa: N802
        self,
        actions: Sequence[Mapping[str, Any]],
        *,
        as_of_session: str | None = None,
        applied_at: str | None = None,
        emit_event: bool = True,
    ) -> list[dict[str, Any]]:
        """Apply corporate actions in deterministic ``(effective_date, action_id)`` order."""
        ordered = sorted(
            actions,
            key=lambda row: (
                str(row.get("effective_date") or ""),
                str(row.get("action_id") or ""),
            ),
        )
        return [
            self.ApplyCorporateAction(
                row,
                as_of_session=as_of_session,
                applied_at=applied_at,
                emit_event=emit_event,
            )
            for row in ordered
        ]

    def _taiwan_capital_pool_id(self) -> str:
        binding = getattr(self, "_cached_binding", None) or {}
        return str(binding.get("capital_pool_id") or "pool-tw-equity-paper")

    @staticmethod
    def _post_broker_paper_order(broker_url: str, payload: dict[str, Any]) -> dict[str, Any]:
        if broker_url == "in-process":
            sim_order = simulate_paper_order(
                capital_pool_id=str(payload.get("capital_pool_id") or "pool-tw-equity-paper"),
                strategy_id=str(payload.get("strategy_id") or "strategy-tw-session-momentum"),
                client_order_id=str(payload.get("client_order_id") or ""),
                correlation_envelope=payload.get("correlation_envelope"),
                symbol=str(payload["symbol"]),
                qty=float(payload["qty"]),
                side=str(payload["side"]),
                order_type=str(payload.get("order_type") or "market"),
                limit_price=payload.get("limit_price"),
                market_price=payload.get("market_price"),
                instrument_id=payload.get("instrument_id"),
                kind=str(payload.get("kind") or "cash_share"),
                multiplier=float(payload.get("multiplier") or 1.0),
                contract_month=payload.get("contract_month"),
                price_basis=payload.get("price_basis"),
            )
            return sim_order.to_dict()
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            broker_url + "/api/broker/paper/orders",
            data=data,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            timeout = int(os.getenv("PANTHEON_BROKER_TIMEOUT_SECONDS", "5"))
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_body = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", "ignore")[:300]
            except Exception:
                detail = ""
            code = int(getattr(exc, "code", 0) or 0)
            err = RuntimeError(f"broker HTTP {code}: {detail}")
            is_definitive_http_reject = 400 <= code < 500 and code not in {408, 425, 429}
            setattr(err, "definitive_rejection", is_definitive_http_reject)
            setattr(err, "uncertain_outcome", not is_definitive_http_reject)
            raise err from exc
        except Exception as exc:
            try:
                setattr(exc, "uncertain_outcome", True)
            except Exception:
                pass
            raise
        try:
            decoded_text = (
                raw_body.decode("utf-8")
                if isinstance(raw_body, (bytes, bytearray))
                else str(raw_body or "")
            )
            body = json.loads(decoded_text or "{}")
        except Exception as exc:
            err = RuntimeError(f"broker response decode failure: {exc}")
            setattr(err, "uncertain_outcome", True)
            raise err from exc
        if not isinstance(body, Mapping):
            err = RuntimeError(f"broker response non-object payload: {str(body)[:200]}")
            setattr(err, "uncertain_outcome", True)
            raise err
        order = body.get("order")
        if not isinstance(order, Mapping):
            err = RuntimeError(f"broker response missing order: {str(body)[:200]}")
            setattr(err, "uncertain_outcome", True)
            raise err
        return dict(order)

    def _build_order_event(
        self,
        event_type: str,
        symbol: str,
        quantity: float,
        action: str,
        *,
        broker_submission_status: str | None = None,
        submitted_to_broker: bool = False,
        metadata: dict[str, Any] | None = None,
        event_id: str | None = None,
        created_at: str | None = None,
    ) -> OrderEvent:
        event_metadata = (
            {}
            if event_type == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE
            else dict(self._current_signal_metadata)
        )
        if metadata:
            event_metadata.update(metadata)
        price_lookup_symbol = (
            str(event_metadata["instrument_id"])
            if event_metadata.get("kind") == "stock_future" and event_metadata.get("instrument_id")
            else symbol
        )
        security = self._security(price_lookup_symbol)
        try:
            event_quantity = _finite_float(quantity, field="event quantity")
        except ValueError:
            event_quantity = 0.0
        try:
            event_price = _finite_float(security.Price, field="event fill price")
        except ValueError:
            event_price = 0.0
        booked = self._last_commit_event_price
        if (
            event_type == "paper_fill_simulated"
            and booked is not None
            and booked[1] == self._fill_count
            and booked[0] == self._resolve_holding_symbol(str(symbol))
        ):
            event_price = booked[2]  # S-session units, as the event quantity
            self._last_commit_event_price = None
        if event_type == "paper_fill_simulated":
            # All fill publishers call `_commit_fill` first.  This marker makes
            # the ordering explicit so downstream code never emits a position
            # snapshot for an uncommitted or rejected paper fill.
            event_metadata["ledger_committed"] = True
            event_metadata["ledger_fill_count"] = int(self._fill_count)
            event_metadata.setdefault(
                "position_quantity",
                float(self._holding(str(symbol)).Quantity),
            )
            event_metadata["ledger_cash"] = float(self._cash)
            if self._paper_account is not None:
                event_metadata["paper_account"] = dict(self._paper_account)
                event_metadata["ledger_initial_cash"] = float(self._initial_cash)
            if self._reversal_info:
                rev = self._reversal_info
                self._reversal_info = None
                event_metadata["reversal"] = {
                    "closed_episode_id": rev["old_episode_id"],
                    "close_quantity": float(rev["close_qty"]),
                    "opened_episode_id": rev["new_episode_id"],
                    "open_quantity": float(rev["open_qty"]),
                }
                if rev["new_episode_id"]:
                    event_metadata["trade_episode_id"] = rev["new_episode_id"]
            elif self._last_fill_episode_id:
                event_metadata["trade_episode_id"] = self._last_fill_episode_id
            else:
                event_metadata.pop("trade_episode_id", None)
        order_event_kwargs: dict[str, Any] = {
            "event_type": event_type,
            "symbol": str(symbol),
            "quantity": event_quantity,
            "fill_price": event_price,
            "action": action,
            "submitted_to_broker": submitted_to_broker,
            "broker_submission_status": broker_submission_status,
            "metadata": event_metadata,
        }
        if event_id is not None:
            order_event_kwargs["event_id"] = str(event_id)
        if created_at is not None:
            order_event_kwargs["created_at"] = str(created_at)
        elif callable(getattr(self, "_session_clock", None)):
            order_event_kwargs["created_at"] = self._current_clock_iso()
        return OrderEvent(**order_event_kwargs)

    def _publish(
        self,
        event_type: str,
        symbol: str,
        quantity: float,
        action: str,
        *,
        broker_submission_status: str | None = None,
        submitted_to_broker: bool = False,
        metadata: dict[str, Any] | None = None,
        event_id: str | None = None,
        created_at: str | None = None,
        prebuilt_event: "OrderEvent | None" = None,
        already_staged: bool = False,
    ) -> None:
        if self._event_sink is None:
            self._reversal_info = None
            return
        if prebuilt_event is not None:
            order_event = prebuilt_event
        else:
            order_event = self._build_order_event(
                event_type,
                symbol,
                quantity,
                action,
                broker_submission_status=broker_submission_status,
                submitted_to_broker=submitted_to_broker,
                metadata=metadata,
                event_id=event_id,
                created_at=created_at,
            )
        if (
            event_type in {"paper_fill_simulated", CORPORATE_ACTION_ADJUSTED_EVENT_TYPE}
            and self._durable_fill_publication
            and not already_staged
            and not self._stage_fill_publication(order_event)
        ):
            # The fill is already committed; keep going so the event is still
            # published in-process, but surface the staging failure.
            log.error(
                "committed paper fill %s could not be staged for durable "
                "lifecycle replay: %s",
                order_event.event_id,
                self._state_error,
            )
        self._event_sink(order_event)

    def SetHoldings(self, symbol: str, target_percent: float) -> None:  # noqa: N802
        security = self._security(symbol)
        holding = self._holding(symbol)
        try:
            target_percent_value = _finite_float(
                target_percent,
                field="target percent",
            )
            price = _finite_float(
                security.Price,
                field="paper fill price",
                positive=True,
            )
            current_quantity = _finite_float(
                holding.Quantity,
                field="current holding quantity",
            )
            self._ensure_starting_cash()
            current_cash = _finite_float(self._cash, field="current cash")
            target_quantity = (self._initial_cash * target_percent_value) / price
            delta = target_quantity - current_quantity
            next_cash = current_cash - (delta * price)
            if not all(math.isfinite(value) for value in (target_quantity, delta, next_cash)):
                raise ValueError("SetHoldings produced non-finite ledger values")
        except ValueError as exc:
            self._reject_invalid_paper_fill(
                str(symbol),
                "set_holdings",
                reason="invalid_set_holdings_fill",
                metadata={"diagnostic": str(exc)},
            )
            return
        if abs(delta) <= 1e-12:
            metadata: dict[str, Any] = {
                "noop_reason": "set_holdings_no_delta",
                "decision_status": "no_order",
                "order_status": "not_submitted",
                "computed_quantity": 0.0,
                "position_quantity": float(current_quantity),
                "target_quantity": float(target_quantity),
                "target_percent": target_percent_value,
                "price": price,
            }
            for field in ("signal_id", "requested_quantity", "quantity_type", "order_type"):
                value = self._current_signal_metadata.get(field)
                if value not in (None, "", [], {}):
                    metadata[field] = value
            self._publish(
                "paper_order_simulated",
                symbol,
                0.0,
                "set_holdings_no_delta_noop",
                broker_submission_status="not_submitted_signal_noop",
                submitted_to_broker=False,
                metadata=metadata,
            )
            return
        self._commit_fill(
            str(symbol),
            next_quantity=target_quantity,
            next_cash=next_cash,
            filled_at=self._current_clock_iso(),
        )
        self._publish(
            "paper_fill_simulated", symbol, delta, "set_holdings",
            metadata={"requested_quantity": abs(delta)},
        )

    def MarketOrder(self, symbol: str, quantity: float) -> None:  # noqa: N802
        security = self._security(symbol)
        holding = self._holding(symbol)
        try:
            fill_quantity = _finite_float(quantity, field="market fill quantity")
            if fill_quantity == 0:
                raise ValueError("market fill quantity must be non-zero")
            price = _finite_float(
                security.Price,
                field="market fill price",
                positive=True,
            )
            current_quantity = _finite_float(
                holding.Quantity,
                field="current holding quantity",
            )
            self._ensure_starting_cash()
            current_cash = _finite_float(self._cash, field="current cash")
            next_quantity = current_quantity + fill_quantity
            next_cash = current_cash - (fill_quantity * price)
            if not math.isfinite(next_quantity) or not math.isfinite(next_cash):
                raise ValueError("market fill produces non-finite ledger values")
        except ValueError as exc:
            self._reject_invalid_paper_fill(
                str(symbol),
                "market_order",
                reason="invalid_market_fill",
                metadata={"diagnostic": str(exc)},
            )
            return
        self._commit_fill(
            str(symbol),
            next_quantity=next_quantity,
            next_cash=next_cash,
            filled_at=self._current_clock_iso(),
        )
        self._publish("paper_fill_simulated", symbol, fill_quantity, "market_order")

    def LimitOrder(self, symbol: str, quantity: float, limit_price: float) -> None:  # noqa: N802
        security = self._security(symbol)
        holding = self._holding(symbol)
        try:
            fill_quantity = _finite_float(quantity, field="limit fill quantity")
            if fill_quantity == 0:
                raise ValueError("limit fill quantity must be non-zero")
            fill_price = _finite_float(
                limit_price,
                field="limit fill price",
                positive=True,
            )
            current_quantity = _finite_float(
                holding.Quantity,
                field="current holding quantity",
            )
            self._ensure_starting_cash()
            current_cash = _finite_float(self._cash, field="current cash")
            next_quantity = current_quantity + fill_quantity
            next_cash = current_cash - (fill_quantity * fill_price)
            if not math.isfinite(next_quantity) or not math.isfinite(next_cash):
                raise ValueError("limit fill produces non-finite ledger values")
        except ValueError as exc:
            self._reject_invalid_paper_fill(
                str(symbol),
                "limit_order",
                reason="invalid_limit_fill",
                metadata={"diagnostic": str(exc)},
            )
            return
        limit_filled_at = self._current_clock_iso()
        self._commit_fill(
            str(symbol),
            next_quantity=next_quantity,
            next_cash=next_cash,
            execution_price=fill_price,
            price_as_of=limit_filled_at,
            price_source="paper_limit_fill",
            filled_at=limit_filled_at,
        )
        self._publish("paper_fill_simulated", symbol, fill_quantity, "limit_order")

    def Liquidate(self, symbol: str) -> None:  # noqa: N802
        security = self._security(symbol)
        holding = self._holding(symbol)
        try:
            quantity = _finite_float(
                holding.Quantity,
                field="liquidation quantity",
            )
        except ValueError as exc:
            self._reject_invalid_paper_fill(
                str(symbol),
                "liquidate",
                reason="invalid_liquidation_fill",
                metadata={"diagnostic": str(exc)},
            )
            return
        if quantity == 0:
            metadata: dict[str, Any] = {
                "noop_reason": "liquidate_without_position",
                "decision_status": "no_order",
                "order_status": "not_submitted",
                "computed_quantity": 0.0,
                "position_quantity": 0.0,
                "price": float(security.Price),
            }
            for field in ("signal_id", "requested_quantity", "quantity_type", "order_type"):
                value = self._current_signal_metadata.get(field)
                if value not in (None, "", [], {}):
                    metadata[field] = value
            self._publish(
                "paper_order_simulated",
                symbol,
                0.0,
                "liquidate_without_position_noop",
                broker_submission_status="not_submitted_signal_noop",
                submitted_to_broker=False,
                metadata=metadata,
            )
            return
        try:
            price = _finite_float(
                security.Price,
                field="liquidation fill price",
                positive=True,
            )
            self._ensure_starting_cash()
            current_cash = _finite_float(self._cash, field="current cash")
            next_cash = current_cash + (quantity * price)
            if not math.isfinite(next_cash):
                raise ValueError("liquidation produces non-finite cash")
        except ValueError as exc:
            self._reject_invalid_paper_fill(
                str(symbol),
                "liquidate",
                reason="invalid_liquidation_fill",
                metadata={"diagnostic": str(exc)},
            )
            return
        self._commit_fill(
            str(symbol),
            next_quantity=0.0,
            next_cash=next_cash,
            filled_at=self._current_clock_iso(),
        )
        self._publish("paper_fill_simulated", symbol, -quantity, "liquidate")

    def SubmitBracketOrder(  # noqa: N802
        self,
        symbol: str,
        *,
        signal_id: str,
        legs: list[dict[str, Any]],
        guard_stage: str,
        broker_submission_status: str,
        submitted_to_broker: bool,
    ) -> dict[str, Any]:
        bracket_order_id = uuid.uuid4().hex
        stored_legs: list[dict[str, Any]] = []
        for index, leg in enumerate(legs, start=1):
            stored_legs.append(
                {
                    "bracket_order_id": bracket_order_id,
                    "leg_id": f"{bracket_order_id}-{index}",
                    "symbol": str(symbol),
                    "signal_id": signal_id,
                    "deployment_stage": guard_stage,
                    "submitted_to_broker": bool(submitted_to_broker),
                    "broker_submission_status": broker_submission_status,
                    "status": "open",
                    "created_at": _iso_now(),
                    **dict(leg),
                }
            )
        self._open_bracket_orders.extend(stored_legs)
        return {
            "bracket_order_id": bracket_order_id,
            "leg_count": len(stored_legs),
            "legs": stored_legs,
        }

    def RecordBracketOrderLogged(  # noqa: N802
        self,
        symbol: str,
        *,
        signal_id: str,
        stop_loss_pct: float,
        take_profit_pct: float,
        broker_submission_status: str,
        submitted_to_broker: bool,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        event_metadata = {
            "signal_id": signal_id,
            "stop_loss_pct": stop_loss_pct,
            "take_profit_pct": take_profit_pct,
        }
        if metadata:
            event_metadata.update(metadata)
        self._publish(
            "bracket_order_logged",
            str(symbol),
            0.0,
            "bracket_submitted_to_broker" if submitted_to_broker else "bracket_logged_only",
            broker_submission_status=broker_submission_status,
            submitted_to_broker=submitted_to_broker,
            metadata=event_metadata,
        )

    def RecordOrderRejected(  # noqa: N802
        self,
        symbol: str,
        *,
        signal_id: str,
        reject_reason: str,
        requested_quantity: float,
        computed_quantity: float,
        quantity_type: str,
        order_type: str,
        broker_submission_status: str,
        submitted_to_broker: bool,
        price: float | None = None,
    ) -> None:
        event_metadata = {
            "signal_id": signal_id,
            "reject_reason": reject_reason,
            "rejection_status": "rejected",
            "order_status": "rejected",
            "requested_quantity": float(requested_quantity),
            "computed_quantity": float(computed_quantity),
            "quantity_type": quantity_type,
            "order_type": order_type,
        }
        if price is not None:
            event_metadata["price"] = float(price)
        self._publish(
            "order_rejection",
            str(symbol),
            0.0,
            "order_rejected",
            broker_submission_status=broker_submission_status,
            submitted_to_broker=submitted_to_broker,
            metadata=event_metadata,
        )

    def RecordSignalNoop(  # noqa: N802
        self,
        symbol: str,
        *,
        signal_id: str,
        noop_reason: str,
        requested_quantity: float,
        quantity_type: str,
        order_type: str,
        broker_submission_status: str,
        submitted_to_broker: bool,
        computed_quantity: float | None = None,
        price: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        event_metadata = {
            "signal_id": signal_id,
            "noop_reason": noop_reason,
            "decision_status": "no_order",
            "order_status": "not_submitted",
            "requested_quantity": float(requested_quantity),
            "quantity_type": quantity_type,
            "order_type": order_type,
        }
        if computed_quantity is not None:
            event_metadata["computed_quantity"] = float(computed_quantity)
        if price is not None:
            event_metadata["price"] = float(price)
        if metadata:
            event_metadata.update(metadata)
        self._publish(
            "paper_order_simulated",
            str(symbol),
            0.0,
            f"{noop_reason}_noop",
            broker_submission_status=broker_submission_status,
            submitted_to_broker=submitted_to_broker,
            metadata=event_metadata,
        )

    def RecordSignalProcessed(self, signal: dict[str, Any]) -> None:  # noqa: N802
        if self._event_sink is None:
            return
        self._event_sink(
            OrderEvent(
                event_type="signal_generation",
                symbol=signal["symbol"],
                quantity=float(signal.get("quantity") or 0.0),
                fill_price=0.0,
                action=signal["action"],
                submitted_to_broker=False,
                metadata=signal,
            )
        )

    def positions(self) -> list[dict[str, Any]]:
        positions: list[dict[str, Any]] = []
        for symbol, holding in sorted(self.Portfolio.items()):
            if holding.Quantity == 0:
                continue
            positions.append(
                {
                    "symbol": symbol,
                    "quantity": holding.Quantity,
                    "price": self._security(symbol).Price,
                }
            )
        for (_b_id, norm_u, inst_id), pos in sorted(
            self._instrument_positions.items(), key=lambda item: item[0][2]
        ):
            if pos.get("kind") != "stock_future":
                continue
            qty = float(pos.get("quantity", 0.0))
            if abs(qty) <= 1e-12:
                continue
            sec_price = float(self._security(inst_id).Price)
            mark_price = sec_price if sec_price > 0 else float(pos.get("mark_price", 0.0))
            positions.append(
                {
                    "symbol": inst_id,
                    "underlying_symbol": str(pos.get("symbol") or norm_u),
                    "instrument_id": inst_id,
                    "kind": "stock_future",
                    "contract": pos.get("contract"),
                    "contract_month": pos.get("contract_month"),
                    "quantity": qty,
                    "multiplier": float(pos.get("multiplier", 1.0)),
                    "average_entry_price": float(pos.get("average_entry_price", 0.0)),
                    "price": mark_price,
                    "initial_margin_reserved": float(pos.get("initial_margin_reserved", 0.0)),
                    "maintenance_margin_required": float(pos.get("maintenance_margin_required", 0.0)),
                    "unrealized_pnl": float(pos.get("unrealized_pnl", 0.0)),
                }
            )
        return positions

    def mark_symbols(self) -> list[str]:
        symbols = {
            symbol
            for symbol, holding in self.Portfolio.items()
            if abs(float(holding.Quantity)) > 1e-12
        }
        for (_b_id, _norm_u, inst_id), pos in self._instrument_positions.items():
            if pos.get("kind") == "stock_future" and abs(float(pos.get("quantity", 0.0))) > 1e-12:
                symbols.add(inst_id)
        return sorted(symbols)

    def open_stock_future_position_records(self) -> list[dict[str, Any]]:
        records: dict[str, dict[str, Any]] = {}
        for (_b_id, norm_u, inst_id), pos in self._instrument_positions.items():
            qty = abs(float(pos.get("quantity", 0.0)))
            if pos.get("kind") != "stock_future" or qty <= 1e-12:
                continue
            records[inst_id] = {
                "instrument_id": inst_id,
                "kind": "stock_future",
                "contract": pos.get("contract"),
                "contract_month": pos.get("contract_month"),
                "underlying": pos.get("normalised_underlying") or norm_u,
                "units": qty,
            }
        return [records[key] for key in sorted(records)]

    def apply_market_marks(self, marks: Mapping[str, MarketMark]) -> None:
        for symbol, mark in marks.items():
            self.SetSecurityMark(
                symbol,
                mark.price,
                as_of=mark.as_of,
                source=mark.source_ref,
            )
            for (_b_id, _norm_u, inst_id), pos in self._instrument_positions.items():
                if inst_id == symbol and pos.get("kind") == "stock_future":
                    self._apply_mark_to_position(
                        pos,
                        mark.price,
                        as_of=mark.as_of,
                        source=mark.source_ref,
                    )

    def authoritative_marks(self) -> dict[str, MarketMark]:
        marks: dict[str, MarketMark] = {}
        for symbol in self.mark_symbols():
            security = self._security(symbol)
            if not security.MarkAuthoritative or not security.MarkAsOf or not security.MarkSource:
                continue
            marks[symbol] = MarketMark(
                symbol=symbol,
                price=float(security.Price),
                as_of=security.MarkAsOf,
                source_ref=security.MarkSource,
            )
        return marks

    def performance_ledger(self) -> dict[str, Any]:
        self.resolve_starting_cash()
        pending = self._pending_performance_pair or {}
        return {
            "binding_id": self._performance_binding_id,
            "initial_cash": float(self._initial_cash),
            "cash": float(self._cash),
            "positions": self.positions(),
            "instrument_positions": self.instrument_positions,
            "realized_pnl": float(self._realized_pnl),
            "total_costs": float(self._total_costs),
            "margin_call_active": bool(self._margin_call_active),
            "margin_call_since": self._margin_call_since,
            "futures_mark_diagnostic": self.futures_mark_diagnostic(),
            "fill_count": int(self._fill_count),
            "ledger_started_at": self._ledger_started_at,
            "first_fill_at": self._first_fill_at,
            "last_fill_at": self._last_fill_at,
            "pending_performance_pair_id": pending.get("pair_id"),
            "state_path": str(self._state_path) if self._state_path else None,
            "state_error": self._state_error,
            "state_load_error": self._state_load_error,
            "state_binding_error": self._state_binding_error,
            "paper_account": self._paper_account,
            "binding_lineage": list(self._binding_lineage),
            "fill_replay": self._fill_replay,
            "applied_corporate_action_ids": list(self._applied_corporate_action_ids),
            "corporate_action_refusals": list(self._corporate_action_refusals),
        }

    def BindPerformanceAccount(  # noqa: N802
        self, binding: Mapping[str, Any], bindings: Iterable[Mapping[str, Any]],
        *, history: Mapping[str, Any],
    ) -> bool:
        """Adopt/recover an account only from a complete committed fill history.

        The caller reads the history before queue consumption. Replay uses an
        isolated algorithm with no event sink and publishes one atomic ledger;
        malformed history cannot expose a partially replayed portfolio.
        """
        try:
            identity = paper_account_identity(binding)
            lineage = verified_paper_account_lineage(binding, bindings)
            ids = [item["binding_id"] for item in lineage]
            if self._state_load_error:
                raise ValueError("paper_account_existing_ledger_unreadable")
            if self._paper_account is not None and self._paper_account != identity:
                raise ValueError("paper_account_ledger_identity_mismatch")
            if self._performance_binding_id and self._performance_binding_id not in ids:
                raise ValueError("paper_account_ledger_binding_not_in_lineage")
            if self._binding_lineage and ids[:len(self._binding_lineage)] != self._binding_lineage:
                raise ValueError("paper_account_ledger_lineage_mismatch")
            if history.get("complete") is not True:
                raise ValueError(history.get("reason") or "paper_account_fill_history_incomplete")
            events = history.get("events")
            if not isinstance(events, list):
                raise ValueError("paper_account_fill_history_unreadable")
            pnl_snapshots = history.get("pnl_snapshots")
            if pnl_snapshots is not None and not isinstance(pnl_snapshots, Mapping):
                raise ValueError("paper_account_fill_history_unreadable")
            corporate_actions = history.get("corporate_actions")
            if corporate_actions is not None and not isinstance(corporate_actions, Sequence):
                raise ValueError("paper_account_fill_history_unreadable")
            replay = self._replay_account_fills(
                identity, ids, events, history.get("initial_cash"),
                pnl_snapshots=pnl_snapshots,
                corporate_actions=corporate_actions,
            )
            if self._starting_cash_resolved and not math.isclose(
                self._initial_cash, replay._initial_cash, abs_tol=1e-9, rel_tol=0.0
            ):
                raise ValueError("paper_account_recorded_starting_cash_mismatch")
            if self._fill_count > replay._fill_count:
                # A fill may be durable locally and waiting in the lifecycle
                # outbox. Never overwrite it with a shorter remote history.
                raise ValueError("paper_account_committed_fill_history_gap")
            missing = self._state_path is None or not self._state_path.exists()
            recover = missing or self._fill_count < replay._fill_count
            if recover and (self._pending_fill_publications or self._pending_performance_pair):
                raise ValueError("paper_account_recovery_has_pending_publications")
            if recover:
                # Persist the recovered object before exposing any of its book.
                replay._state_path = self._state_path
                replay._paper_account = identity
                replay._binding_lineage = ids
                replay._performance_binding_id = ids[-1]
                replay._drawdown_ladder = self._drawdown_ladder  # a recovered book keeps its ladder state
                replay._ledger_revision = self._ledger_revision  # revisions keep rising across a rebuild
                replay._fill_replay = {
                    "event_count": len(events),
                    "first_event_id": replay._replay_event_ids[0] if events else None,
                    "last_event_id": replay._replay_event_ids[-1] if events else None,
                }
                if replay._verified_closed_segments:
                    replay._fill_replay["verified_closed_segments"] = list(
                        replay._verified_closed_segments
                    )
                if not replay._persist_state():
                    raise ValueError("paper_account_replay_persistence_failed")
                # Copy only durable book fields; retain runtime dependencies,
                # event sink, risk policy and execution configuration.
                for field in (
                    "_initial_cash", "_cash", "_starting_cash_resolved", "Portfolio", "Securities",
                    "_instrument_positions", "_realized_pnl", "_total_costs", "_fill_count",
                    "_first_fill_at", "_last_fill_at", "_ledger_started_at", "_active_episodes",
                    "_paper_account", "_binding_lineage", "_performance_binding_id", "_fill_replay",
                    "_performance_window_state",
                    "_applied_corporate_action_ids", "_corporate_action_refusals",
                    "_applied_corporate_action_units",
                    "_turnover_by_session", "_ledger_revision", "_published_book",
                ):
                    setattr(self, field, getattr(replay, field))
            else:
                # Keep the live cash/PnL/marks and outboxes. Adoption only
                # changes ownership after validating forward lineage.
                if ids[-1] != self._performance_binding_id and (self._pending_performance_pair or self._pending_fill_publications):
                    raise ValueError("paper_account_adoption_has_pending_performance_pair")
                checkpoint = (self._paper_account, self._binding_lineage,
                              self._performance_binding_id, self._instrument_positions,
                              self._turnover_by_session)
                if self._turnover_by_session is None:
                    self._turnover_by_session = dict(replay._turnover_by_session or {})
                replay_sessions_by_inst = {
                    (u_code, inst_id): (pos.get("opened_session"), pos.get("last_fill_session"))
                    for (_rb, u_code, inst_id), pos in replay._instrument_positions.items()
                    if abs(float(pos.get("quantity", 0.0))) > 1e-12
                }
                rekeyed = {}
                for (_old, underlying, instrument), position in self._instrument_positions.items():
                    key = (ids[-1], underlying, instrument)
                    if key in rekeyed:
                        raise ValueError("paper_account_instrument_position_collision")
                    pos_copy = dict(position, persona_binding_id=ids[-1])
                    if abs(float(pos_copy.get("quantity", 0.0))) > 1e-12:
                        rep_sessions = replay_sessions_by_inst.get((underlying, instrument))
                        if rep_sessions is not None:
                            rep_opened, rep_last = rep_sessions
                            saved_opened = pos_copy.get("opened_session")
                            saved_last = pos_copy.get("last_fill_session")
                            # A saved date later than the verified history was
                            # written by the old commit-clock rule: use the history.
                            if rep_opened and (not saved_opened or str(rep_opened) < str(saved_opened)):
                                pos_copy["opened_session"] = rep_opened
                            if rep_last and (not saved_last or str(rep_last) < str(saved_last)):
                                pos_copy["last_fill_session"] = rep_last
                    rekeyed[key] = pos_copy
                self._paper_account = identity
                self._binding_lineage = ids
                self._performance_binding_id = ids[-1]
                self._instrument_positions = rekeyed
                if not self._persist_state():
                    (self._paper_account, self._binding_lineage,
                     self._performance_binding_id, self._instrument_positions,
                     self._turnover_by_session) = checkpoint
                    raise ValueError("paper_account_adoption_persistence_failed")
            self._state_binding_error = None
            return True
        except (ValueError, TypeError, KeyError) as exc:
            self._state_binding_error = str(exc)
            return False

    @staticmethod
    def _is_futures_fill_metadata(metadata: Mapping[str, Any]) -> bool:
        return (
            metadata.get("kind") in {"stock_future", "future", "futures"}
            or str(metadata.get("instrument_id", "")).startswith("ssf:")
            or str(metadata.get("symbol", "")).startswith("ssf:")
        )

    @classmethod
    def _is_legacy_missing_cost_cash_fill(
        cls, symbol: Any, metadata: Mapping[str, Any],
    ) -> bool:
        return (
            isinstance(symbol, str)
            and bool(symbol.strip())
            and cls._taiwan_underlying_key(symbol) is not None
            and any(key not in metadata for key in ("fee", "tax"))
        )

    @classmethod
    def _verify_closed_ancestor_segment(
        cls,
        identity: dict[str, str],
        closed_bid: str,
        seg_events: list[tuple[datetime, str, dict[str, Any]]],
        starting_cash: float,
        pnl_snapshots: Mapping[str, Any] | None,
    ) -> tuple[float, float]:
        """Verify a retired ancestor segment ended flat with matching terminal snapshot.

        Covers legacy Taiwan cash-share fills lacking fee/tax keys and
        stock-future round trips without settlement rows. Retains explicitly
        recorded non-negative fee/tax components without inventing missing
        costs, and fails closed on any open position, sequence gap,
        missing/mismatched snapshot, or cash drift.
        """
        net_by_instrument: dict[tuple[str, Any], float] = {}
        last_fill_ledger_cash: float | None = None
        known_costs = 0.0
        for idx, (_at, _eid, event) in enumerate(seg_events, 1):
            metadata, metrics = event["metadata"], event["metrics"]
            if metadata.get("paper_account") not in (None, identity):
                raise ValueError("paper_account_fill_account_mismatch")
            count = metadata.get("ledger_fill_count")
            if isinstance(count, bool) or not isinstance(count, int) or count != idx:
                raise ValueError("paper_account_committed_fill_sequence_gap")
            raw_cash = metadata.get("ledger_cash")
            if raw_cash is None or isinstance(raw_cash, bool):
                raise ValueError("paper_account_closed_segment_ledger_cash_missing")
            try:
                fill_ledger_cash = _finite_float(
                    raw_cash, field="paper_account_closed_segment_ledger_cash",
                )
            except ValueError:
                raise ValueError("paper_account_closed_segment_ledger_cash_invalid") from None
            symbol = metadata.get("symbol")
            if not isinstance(symbol, str) or not symbol.strip():
                raise ValueError("paper_account_fill_symbol_missing")
            raw_qty = metrics.get("fill_quantity")
            if isinstance(raw_qty, bool):
                raise ValueError("paper_account_fill_quantity_invalid")
            quantity = _finite_float(raw_qty, field="paper_account_fill_quantity")
            if quantity == 0:
                raise ValueError("paper_account_zero_fill_quantity")
            raw_price = metrics.get("fill_price")
            if isinstance(raw_price, bool):
                raise ValueError("paper_account_fill_price_invalid")
            _finite_float(raw_price, field="paper_account_fill_price", positive=True)
            for key in ("fee", "tax"):
                if key in metadata:
                    raw_cost = metadata[key]
                    if raw_cost is None or isinstance(raw_cost, bool):
                        raise ValueError(f"paper_account_fill_{key}_invalid")
                    cost_val = _finite_float(raw_cost, field=f"paper_account_fill_{key}")
                    if cost_val < 0:
                        raise ValueError("paper_account_negative_fill_cost")
                    known_costs += cost_val
            if cls._is_futures_fill_metadata(metadata):
                inst_id = str(metadata.get("instrument_id") or "").strip()
                if not inst_id:
                    if symbol.strip().startswith("ssf:"):
                        inst_id = symbol.strip()
                    else:
                        raise ValueError("paper_account_closed_segment_instrument_missing")
                inst_key: tuple[str, Any] = ("stock_future", inst_id)
            else:
                tw_key = cls._taiwan_underlying_key(symbol)
                inst_key = ("cash_share", tw_key if tw_key is not None else symbol.strip())
            net_by_instrument[inst_key] = net_by_instrument.get(inst_key, 0.0) + quantity
            last_fill_ledger_cash = fill_ledger_cash
        if not net_by_instrument or any(abs(qty) > 1e-12 for qty in net_by_instrument.values()):
            raise ValueError("paper_account_closed_segment_open_position")
        if (
            not isinstance(pnl_snapshots, Mapping)
            or closed_bid not in pnl_snapshots
            or not isinstance(pnl_snapshots[closed_bid], Mapping)
        ):
            raise ValueError("paper_account_closed_segment_snapshot_missing")
        snap = pnl_snapshots[closed_bid]
        snap_meta = snap.get("metadata")
        if snap_meta is not None and not isinstance(snap_meta, Mapping):
            raise ValueError("paper_account_closed_segment_snapshot_invalid")
        snap_meta = snap_meta or {}
        snap_bid = snap.get("binding_id") or snap.get("runtime_binding_id")
        if (
            snap.get("event_type") != "pnl_snapshot"
            or snap_bid != closed_bid
            or snap.get("runtime_binding_id", snap_bid) != snap_bid
            or snap_meta.get("binding_id") not in (None, snap_bid)
            or snap_meta.get("runtime_binding_id") not in (None, snap_bid)
            or snap.get("deployment_stage") != "paper"
            or any(snap.get(key) != value for key, value in identity.items() if key != "deployment_mode")
            or any(snap_meta.get(key) not in (None, value) for key, value in identity.items() if key != "deployment_mode")
            or snap_meta.get("paper_account") not in (None, identity)
        ):
            raise ValueError("paper_account_closed_segment_snapshot_identity_mismatch")
        if snap.get("created_at") is not None:
            _, snap_dt = _parse_ledger_timestamp(
                snap.get("created_at"), field="paper_account_closed_segment_snapshot_time",
            )
            if snap_dt < seg_events[-1][0]:
                raise ValueError("paper_account_closed_segment_snapshot_predates_fill")
        snap_metrics = snap.get("metrics")
        if not isinstance(snap_metrics, Mapping):
            raise ValueError("paper_account_closed_segment_snapshot_invalid")
        snap_fill_count = snap_metrics.get("fill_count")
        if (
            isinstance(snap_fill_count, bool)
            or not isinstance(snap_fill_count, int)
            or snap_fill_count != len(seg_events)
        ):
            raise ValueError("paper_account_closed_segment_snapshot_fill_count_mismatch")
        snap_open = snap_metrics.get("open_position_count")
        if isinstance(snap_open, bool) or not isinstance(snap_open, int):
            raise ValueError("paper_account_closed_segment_snapshot_invalid")
        if snap_open != 0:
            raise ValueError("paper_account_closed_segment_open_position")
        raw_snap_init = snap_metrics.get("initial_cash")
        if raw_snap_init is None or isinstance(raw_snap_init, bool):
            raise ValueError("paper_account_closed_segment_initial_cash_mismatch")
        try:
            snap_init = _finite_float(
                raw_snap_init, field="paper_account_closed_segment_initial_cash", positive=True,
            )
        except ValueError:
            raise ValueError("paper_account_closed_segment_initial_cash_mismatch") from None
        if not math.isclose(snap_init, starting_cash, abs_tol=1e-9, rel_tol=0.0):
            raise ValueError("paper_account_closed_segment_initial_cash_mismatch")
        raw_snap_cash = snap_metrics.get("cash")
        if raw_snap_cash is None or isinstance(raw_snap_cash, bool):
            raise ValueError("paper_account_closed_segment_ledger_cash_mismatch")
        try:
            snap_cash = _finite_float(raw_snap_cash, field="paper_account_closed_segment_cash")
        except ValueError:
            raise ValueError("paper_account_closed_segment_ledger_cash_mismatch") from None
        if last_fill_ledger_cash is None or not math.isclose(
            snap_cash, last_fill_ledger_cash, rel_tol=1e-12, abs_tol=1e-8,
        ):
            raise ValueError("paper_account_closed_segment_ledger_cash_mismatch")
        total_known_costs = _finite_float(
            known_costs, field="paper_account_closed_segment_known_costs",
        )
        return float(snap_cash), float(total_known_costs)

    @classmethod
    def _replay_account_fills(
        cls, identity: dict[str, str], binding_ids: list[str],
        events: list[Any], initial_cash: Any,
        *, pnl_snapshots: Mapping[str, Any] | None = None,
        corporate_actions: Sequence[Mapping[str, Any]] | None = None,
        as_of_session: str | None = None,
    ) -> PaperExecutionAlgorithm:
        if isinstance(initial_cash, bool):
            raise ValueError("paper_account_recorded_starting_cash_invalid")
        starting_cash = _finite_float(initial_cash, field="paper_account_recorded_starting_cash", positive=True)
        replay = cls(initial_cash=starting_cash)
        ordered: list[tuple[datetime, str, dict[str, Any]]] = []
        event_actions: list[dict[str, Any]] = []
        seen: set[str] = set()
        for event in events:
            if not isinstance(event, dict):
                raise ValueError("paper_account_unreadable_fill_event")
            ev_type = event.get("event_type")
            if ev_type not in {"paper_fill_simulated", CORPORATE_ACTION_ADJUSTED_EVENT_TYPE}:
                raise ValueError("paper_account_unreadable_fill_event")
            metadata = event.get("metadata")
            if not isinstance(metadata, dict) or not isinstance(event.get("metrics"), dict):
                raise ValueError("paper_account_unreadable_fill_event")
            bid = event.get("binding_id") or event.get("runtime_binding_id")
            if bid not in binding_ids or any(
                event.get(key) != value for key, value in identity.items() if key != "deployment_mode"
            ) or event.get("deployment_stage") != "paper":
                raise ValueError("paper_account_fill_identity_mismatch")
            if event.get("runtime_binding_id", bid) != bid:
                raise ValueError("paper_account_uncommitted_or_conflicting_fill")
            eid = event.get("event_id")
            if not isinstance(eid, str) or not eid.strip() or eid in seen:
                raise ValueError("paper_account_duplicate_or_missing_fill_event_id")
            seen.add(eid)
            if ev_type == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE:
                if metadata.get("paper_account") not in (None, identity):
                    raise ValueError("paper_account_fill_account_mismatch")
                event_actions.append(dict(metadata))
                continue
            if metadata.get("ledger_committed") is not True:
                raise ValueError("paper_account_uncommitted_or_conflicting_fill")
            _, stamp = _parse_ledger_timestamp(event.get("created_at"), field="paper_account_fill_time")
            ordered.append((stamp, eid, event))
        ordered.sort(key=lambda item: (item[0], item[1]))
        local_counts: dict[str, int] = {}
        replay._replay_event_ids = []
        replay._verified_closed_segments = []
        if ordered:
            replay._ledger_started_at = ordered[0][2]["created_at"]
        non_strict_bindings: list[str] = []
        non_strict_seen: set[str] = set()
        for _at, _eid, event in ordered:
            meta = event["metadata"]
            bid = event.get("binding_id") or event.get("runtime_binding_id")
            if (
                cls._is_futures_fill_metadata(meta)
                or cls._is_legacy_missing_cost_cash_fill(meta.get("symbol"), meta)
            ) and bid not in non_strict_seen:
                non_strict_seen.add(bid)
                non_strict_bindings.append(bid)
        start_index = 0
        if non_strict_bindings:
            ancestors = set(binding_ids[:-1])
            for bid in non_strict_bindings:
                if bid not in ancestors:
                    if any(
                        cls._is_futures_fill_metadata(ev["metadata"])
                        for _at, _eid, ev in ordered
                        if (ev.get("binding_id") or ev.get("runtime_binding_id")) == bid
                    ):
                        raise ValueError("paper_account_futures_recovery_requires_settlement_history")
                    raise ValueError("paper_account_fill_costs_missing")
            if len(non_strict_bindings) > 1:
                raise ValueError("paper_account_closed_segment_multiple_unsupported")
            closed_bid = non_strict_bindings[0]
            seg_events = [
                item for item in ordered
                if (item[2].get("binding_id") or item[2].get("runtime_binding_id")) == closed_bid
            ]
            if ordered[:len(seg_events)] != seg_events:
                raise ValueError("paper_account_closed_segment_not_initial")
            snap_cash, known_costs = cls._verify_closed_ancestor_segment(
                identity, closed_bid, seg_events, starting_cash, pnl_snapshots,
            )
            gross_segment_pnl = _finite_float(
                (float(snap_cash) - float(starting_cash)) + float(known_costs),
                field="paper_account_closed_segment_realized_pnl",
            )
            replay._performance_binding_id = binding_ids[-1]
            replay._paper_account = identity
            replay._cash = float(snap_cash)
            replay._realized_pnl = gross_segment_pnl
            replay._total_costs = float(known_costs)
            replay._fill_count = len(seg_events)
            replay._first_fill_at = seg_events[0][2]["created_at"]
            replay._last_fill_at = seg_events[-1][2]["created_at"]
            replay._replay_event_ids.extend(eid for _at, eid, _ev in seg_events)
            replay._verified_closed_segments.append(closed_bid)
            for _at, _eid, seg_event in seg_events:
                seg_meta, seg_metrics = seg_event["metadata"], seg_event.get("metrics") or {}
                try:
                    notional = abs(
                        float(seg_metrics.get("fill_quantity")) * float(seg_meta.get("multiplier") or 1.0)
                        * float(seg_metrics.get("fill_price"))
                    )
                except (TypeError, ValueError):
                    continue
                if math.isfinite(notional):
                    replay._note_turnover(cls._fill_trade_session(
                        is_market=str(seg_meta.get("order_type") or "market").lower() == "market",
                        price_as_of=seg_meta.get("market_price_as_of"),
                        filled_at=seg_event.get("created_at"),
                    ), notional)
            local_counts[closed_bid] = len(seg_events)
            start_index = len(seg_events)

        # Deduplicate corporate actions (governed reader rows + any lifecycle
        # corporate-action events) and interleave in ex-date order between fills.
        dedup_actions: dict[str, dict[str, Any]] = {}
        raw_action_inputs: list[Mapping[str, Any]] = []
        if corporate_actions:
            raw_action_inputs.extend(corporate_actions)
        raw_action_inputs.extend(event_actions)
        for idx, act in enumerate(raw_action_inputs):
            if not isinstance(act, Mapping):
                continue
            aid = str(act.get("action_id") or "").strip() or f"__invalid_action_{idx}"
            if aid not in dedup_actions:
                dedup_actions[aid] = dict(act)

        # An action goes before the first fill (committed order) whose trade
        # session is on or after its ex-date; later fills priced before it are
        # booked in post-action units exactly as the live path does.
        pending_actions: list[tuple[str, str, dict[str, Any]]] = []
        for aid, act in dedup_actions.items():
            eff = str(act.get("effective_date") or "").strip()
            if as_of_session is not None and eff:
                try:
                    if date.fromisoformat(eff) > date.fromisoformat(str(as_of_session)[:10]):
                        continue
                except ValueError:
                    pass
            try:
                eff_key = date.fromisoformat(eff).isoformat()
            except ValueError:
                eff_key = "9999-12-31"
            pending_actions.append((eff_key, aid, act))
        pending_actions.sort(key=lambda item: (item[0], item[1]))
        timeline: list[tuple[str, Any, Any]] = []
        for _stamp, eid, event in ordered[start_index:]:
            ev_meta = event["metadata"]
            ev_session = cls._fill_trade_session(
                is_market=str(ev_meta.get("order_type") or "market").lower() == "market",
                price_as_of=ev_meta.get("market_price_as_of"),
                filled_at=event.get("created_at"),
            ) or "0000-00-00"
            fill_symbol = ev_meta.get("symbol")
            # Only actions on the filled symbol move ahead of this fill; others
            # wait for a fill of their own symbol (or the post-loop flush).
            due = [
                item for item in pending_actions
                if item[0] <= ev_session and symbol_matches_corporate_action(fill_symbol, item[2])
            ]
            for item in due:
                pending_actions.remove(item)
                timeline.append(("corporate_action", item[1], item[2]))
            timeline.append(("fill", eid, event))
        timeline.extend(("corporate_action", aid, act) for _eff, aid, act in pending_actions)

        for kind, item_id, item_payload in timeline:
            if kind == "corporate_action":
                replay._performance_binding_id = binding_ids[-1]
                replay._paper_account = identity
                eff = str(item_payload.get("effective_date") or "").strip()
                replay.ApplyCorporateAction(
                    item_payload,
                    as_of_session=as_of_session,
                    applied_at=f"{eff}T01:00:00Z" if eff else _iso_now(),
                    emit_event=False,
                )
                continue
            eid = item_id
            event = item_payload
            metadata, metrics = event["metadata"], event.get("metrics") or {}
            bid = event.get("binding_id") or event.get("runtime_binding_id")
            local_counts[bid] = local_counts.get(bid, 0) + 1
            expected = replay._fill_count + 1 if metadata.get("paper_account") else local_counts[bid]
            count = metadata.get("ledger_fill_count")
            if isinstance(count, bool) or not isinstance(count, int) or count != expected:
                raise ValueError("paper_account_committed_fill_sequence_gap")
            if metadata.get("paper_account") not in (None, identity):
                raise ValueError("paper_account_fill_account_mismatch")
            # Futures need settlement/margin events too: refusing them is safer
            # than inventing a cash-share book from a derivative fill.
            if cls._is_futures_fill_metadata(metadata):
                raise ValueError("paper_account_futures_recovery_requires_settlement_history")
            symbol = metadata.get("symbol")
            if not isinstance(symbol, str) or not symbol.strip():
                raise ValueError("paper_account_fill_symbol_missing")
            quantity = _finite_float(metrics.get("fill_quantity"), field="paper_account_fill_quantity")
            price = _finite_float(metrics.get("fill_price"), field="paper_account_fill_price", positive=True)
            if quantity == 0:
                raise ValueError("paper_account_zero_fill_quantity")
            if cls._is_legacy_missing_cost_cash_fill(symbol, metadata):
                raise ValueError("paper_account_fill_costs_missing")
            costs = 0.0
            for key in ("fee", "tax"):
                value = _finite_float(metadata.get(key, 0.0), field=f"paper_account_fill_{key}")
                if value < 0:
                    raise ValueError("paper_account_negative_fill_cost")
                costs += value
            replay._performance_binding_id = binding_ids[-1]
            replay._paper_account = identity
            replay._current_signal_metadata = dict(metadata)
            # Instrument positions are account positions after adoption.
            replay._current_signal_metadata["persona_binding_id"] = binding_ids[-1]
            previous = replay._holding(replay._resolve_holding_symbol(symbol)).Quantity
            replay._commit_fill(
                symbol, next_quantity=previous + quantity,
                next_cash=replay._cash - quantity * price - costs,
                cost_delta=costs, execution_price=price,
                price_as_of=event["created_at"], price_source="committed_paper_fill_replay",
                filled_at=event["created_at"],
                is_market=str(metadata.get("order_type") or "market").lower() == "market",
                trade_session_price_as_of=metadata.get("market_price_as_of"),
            )
            replay._first_fill_at = ordered[0][2]["created_at"]
            replay._last_fill_at = event["created_at"]
            replay._replay_event_ids.append(eid)
        return replay

    def _rekey_default_instrument_positions(self, binding_id: str) -> None:
        if not binding_id or binding_id == "default":
            return
        rekeyed: dict[tuple[str, str, str], dict[str, Any]] = {}
        for (b_id, norm_u, inst_id), pos in self._instrument_positions.items():
            eff_b = binding_id if b_id in ("", "default") else b_id
            rec = dict(pos)
            rec["persona_binding_id"] = eff_b
            rekeyed[(eff_b, norm_u, inst_id)] = rec
        self._instrument_positions = rekeyed

    def BindPerformanceBinding(self, binding_id: str | None) -> bool:  # noqa: N802
        if self._state_load_error:
            return False
        if self._loaded_state_missing_binding_id:
            return False
        candidate = str(binding_id or "").strip()
        if not candidate:
            self._state_binding_error = "performance binding identity is missing"
            return False
        if self._performance_binding_id:
            if self._performance_binding_id != candidate:
                self._state_binding_error = (
                    "performance ledger binding mismatch: "
                    f"state={self._performance_binding_id} runtime={candidate}"
                )
                return False
            self._state_binding_error = None
            self._rekey_default_instrument_positions(candidate)
            if self._state_error:
                self._persist_state()
            return self._state_error is None
        self._performance_binding_id = candidate
        self._state_binding_error = None
        self._rekey_default_instrument_positions(candidate)
        self._persist_state()
        return self._state_error is None

    def performance_window_state(self) -> dict[str, Any]:
        return json.loads(json.dumps(self._performance_window_state))

    def pending_performance_pair(self) -> dict[str, Any] | None:
        if self._pending_performance_pair is None:
            return None
        return json.loads(json.dumps(self._pending_performance_pair))

    @staticmethod
    def _validated_performance_pair(
        payload: Mapping[str, Any],
        *,
        binding_id: str,
    ) -> dict[str, Any]:
        try:
            candidate = json.loads(json.dumps(dict(payload), allow_nan=False))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"pending performance pair is not strict JSON: {exc}") from exc
        if candidate.get("schema_version") != "paper_performance_pair.v1":
            raise ValueError("unsupported pending performance pair schema")
        pair_id = str(candidate.get("pair_id") or "").strip()
        try:
            uuid.UUID(pair_id)
        except (ValueError, AttributeError) as exc:
            raise ValueError("pending performance pair_id must be a UUID") from exc
        if str(candidate.get("binding_id") or "").strip() != binding_id:
            raise ValueError("pending performance pair binding mismatch")
        valuation_as_of, _ = _parse_ledger_timestamp(
            candidate.get("valuation_as_of"),
            field="pending_performance_pair.valuation_as_of",
        )
        staged_at, _ = _parse_ledger_timestamp(
            candidate.get("staged_at"),
            field="pending_performance_pair.staged_at",
        )
        next_window = candidate.get("next_window")
        if not isinstance(next_window, dict):
            raise ValueError("pending performance pair next_window must be an object")
        # Validate the staged window before it can ever replace the committed
        # drawdown state. This also rejects malformed/non-finite observations.
        staged_tracker = RollingDrawdownTracker()
        staged_tracker.restore(next_window)
        if str(next_window.get("latest_as_of") or "") != valuation_as_of:
            raise ValueError("pending performance pair next_window as-of mismatch")
        events = candidate.get("events")
        expected_types = ("pnl_snapshot", "drawdown_snapshot")
        if not isinstance(events, dict) or set(events) != set(expected_types):
            raise ValueError("pending performance pair must contain exactly two event legs")
        event_ids: set[str] = set()
        validated_events: dict[str, Any] = {}
        for event_type in expected_types:
            leg = events.get(event_type)
            if not isinstance(leg, dict) or not isinstance(leg.get("acked"), bool):
                raise ValueError(f"pending {event_type} leg must contain boolean acked")
            event_payload = leg.get("payload")
            if not isinstance(event_payload, dict):
                raise ValueError(f"pending {event_type} payload must be an object")
            if event_payload.get("event_type") != event_type:
                raise ValueError(f"pending {event_type} payload type mismatch")
            event_created_at, _ = _parse_ledger_timestamp(
                event_payload.get("created_at"),
                field=f"pending_performance_pair.{event_type}.created_at",
            )
            if event_created_at != staged_at:
                raise ValueError(f"pending {event_type} created_at mismatch")
            event_id = str(event_payload.get("event_id") or "").strip()
            try:
                uuid.UUID(event_id)
            except (ValueError, AttributeError) as exc:
                raise ValueError(f"pending {event_type} event_id must be a UUID") from exc
            if event_id in event_ids:
                raise ValueError("pending performance pair event IDs must be distinct")
            event_ids.add(event_id)
            if str(event_payload.get("binding_id") or "").strip() != binding_id:
                raise ValueError(f"pending {event_type} payload binding mismatch")
            if str(event_payload.get(f"{'pnl' if event_type == 'pnl_snapshot' else 'drawdown'}_as_of") or "") != valuation_as_of:
                raise ValueError(f"pending {event_type} as-of mismatch")
            metadata = event_payload.get("metadata")
            if not isinstance(metadata, dict) or metadata.get("performance_pair_id") != pair_id:
                raise ValueError(f"pending {event_type} pair metadata mismatch")
            if metadata.get("performance_pair_leg") != event_type:
                raise ValueError(f"pending {event_type} leg metadata mismatch")
            metrics = event_payload.get("metrics")
            if not isinstance(metrics, dict):
                raise ValueError(f"pending {event_type} metrics must be an object")
            if event_type == "pnl_snapshot":
                if "pnl" not in metrics or "drawdown_pct" in metrics or "drawdown" in metrics:
                    raise ValueError("pending pnl leg has invalid primary metrics")
                _finite_float(metrics["pnl"], field="pending pnl metric")
            else:
                if "drawdown_pct" not in metrics or "pnl" in metrics:
                    raise ValueError("pending drawdown leg has invalid primary metrics")
                drawdown = _finite_float(
                    metrics["drawdown_pct"],
                    field="pending drawdown metric",
                )
                if not 0 <= drawdown <= 1:
                    raise ValueError("pending drawdown metric must be in [0, 1]")
            validated_events[event_type] = leg
        candidate.update(
            {
                "pair_id": pair_id,
                "binding_id": binding_id,
                "valuation_as_of": valuation_as_of,
                "staged_at": staged_at,
                "events": validated_events,
            }
        )
        return candidate

    def stage_performance_pair(self, payload: Mapping[str, Any]) -> bool:
        if self._pending_performance_pair is not None:
            self._state_error = "pending performance pair already exists"
            return False
        binding_id = str(self._performance_binding_id or "").strip()
        if not binding_id:
            self._state_error = "pending performance pair requires a bound ledger"
            return False
        try:
            candidate = self._validated_performance_pair(payload, binding_id=binding_id)
        except (TypeError, ValueError) as exc:
            self._state_error = f"{type(exc).__name__}: {exc}"
            return False
        self._pending_performance_pair = candidate
        if not self._persist_state():
            self._pending_performance_pair = None
            return False
        return True

    def ack_performance_pair_leg(self, pair_id: str, event_type: str) -> bool:
        pending = self._pending_performance_pair
        if pending is None or pending.get("pair_id") != pair_id:
            self._state_error = "pending performance pair identity mismatch"
            return False
        leg = pending.get("events", {}).get(event_type)
        if not isinstance(leg, dict):
            self._state_error = "pending performance pair leg is missing"
            return False
        if leg.get("acked") is True:
            return True
        previous = json.loads(json.dumps(pending))
        leg["acked"] = True
        if not self._persist_state():
            self._pending_performance_pair = previous
            return False
        return True

    def finalize_performance_pair(self, pair_id: str) -> bool:
        pending = self._pending_performance_pair
        if pending is None or pending.get("pair_id") != pair_id:
            self._state_error = "pending performance pair identity mismatch"
            return False
        events = pending.get("events", {})
        if not all(
            isinstance(events.get(event_type), dict)
            and events[event_type].get("acked") is True
            for event_type in ("pnl_snapshot", "drawdown_snapshot")
        ):
            self._state_error = "pending performance pair is not fully acknowledged"
            return False
        previous_window = self._performance_window_state
        previous_pending = pending
        self._performance_window_state = json.loads(json.dumps(pending["next_window"]))
        self._pending_performance_pair = None
        if not self._persist_state():
            self._performance_window_state = previous_window
            self._pending_performance_pair = previous_pending
            return False
        return True

    def save_performance_window(self, payload: Mapping[str, Any]) -> bool:
        try:
            serialized = json.dumps(dict(payload), allow_nan=False)
            candidate = json.loads(serialized)
        except (TypeError, ValueError) as exc:
            self._state_error = f"{type(exc).__name__}: {exc}"
            return False
        previous = self._performance_window_state
        self._performance_window_state = candidate
        if not self._persist_state():
            self._performance_window_state = previous
            return False
        return self._state_error is None

    def pending_fill_publications(self) -> list[dict[str, Any]]:
        """Committed fills whose lifecycle events are not yet durably admitted."""
        return json.loads(json.dumps(self._pending_fill_publications))

    def _stage_fill_publication(self, event: "OrderEvent") -> bool:
        previous = self._pending_fill_publications
        if any(
            isinstance(r, Mapping) and r.get("event_id") == event.event_id
            for r in previous
        ):
            return True
        record = json.loads(json.dumps(event.to_dict(), allow_nan=False))
        self._pending_fill_publications = [*previous, record]
        if not self._persist_state():
            self._pending_fill_publications = previous
            return False
        return True

    def ack_fill_publication(self, event_id: str) -> bool:
        previous = self._pending_fill_publications
        remaining = [r for r in previous if r.get("event_id") != event_id]
        if len(remaining) == len(previous):
            return True
        self._pending_fill_publications = remaining
        if not self._persist_state():
            self._pending_fill_publications = previous
            return False
        return True

    def _note_turnover(self, session: str | None, notional: float) -> None:
        book = self._turnover_by_session
        if book is None or not session:
            return
        book[session] = round(float(book.get(session, 0.0)) + float(notional), 6)
        for old in sorted(book)[:-LEDGER_TURNOVER_SESSION_KEEP]:
            del book[old]

    def published_ledger_book(self) -> dict[str, Any] | None:
        """The book of the last successfully persisted ledger state (never live fields)."""
        if self._state_path is None and self._starting_cash_resolved:
            self._publish_book(self._persist_payload())  # nothing is saved to disk: the live book is the book
        book = self._published_book
        return json.loads(json.dumps(book)) if book is not None else None

    def _record_fill(self, *, filled_at: str | None = None) -> None:
        effective_filled_at = str(filled_at).strip() if filled_at else self._current_clock_iso()
        if self._fill_count == 0 or self._first_fill_at is None:
            self._first_fill_at = effective_filled_at
        self._fill_count += 1
        self._last_fill_at = effective_filled_at
        if not self._persist_state():
            raise RuntimeError(
                "paper fill ledger persistence failed: "
                f"{self._state_error or 'unknown persistence error'}"
            )

    def _commit_fill(
        self,
        symbol: str,
        *,
        next_quantity: float,
        next_cash: float,
        cost_delta: float = 0.0,
        execution_price: float | None = None,
        price_as_of: str | None = None,
        price_source: str = "paper_fill",
        filled_at: str | None = None,
        is_market: bool = False,
        trade_session_price_as_of: str | None = None,
    ) -> float | None:
        """Atomically mutate and persist a fill before any fill event is published.

        Returns the booked quantity (post-action units when the fill is priced
        before an applied ex-date; the published event stays in the fill's
        own session units so replay applies the action itself).
        """
        holding_symbol = self._resolve_holding_symbol(symbol)
        holding = self._holding(holding_symbol)
        security = self._security(symbol)
        holding_security = self._security(holding_symbol)
        tw_key = self._taiwan_underlying_key(symbol)
        alias_quantities: dict[str, float] = {}
        if tw_key is not None:
            for existing_symbol, existing_holding in self.Portfolio.items():
                if existing_symbol != holding_symbol and self._taiwan_underlying_key(existing_symbol) == tw_key:
                    alias_quantities[existing_symbol] = existing_holding.Quantity
        checkpoint = {
            "quantity": holding.Quantity,
            "alias_quantities": dict(alias_quantities),
            "cash": self._cash,
            "fill_count": self._fill_count,
            "first_fill_at": self._first_fill_at,
            "last_fill_at": self._last_fill_at,
            "price": security.Price,
            "mark_as_of": security.MarkAsOf,
            "mark_source": security.MarkSource,
            "mark_authoritative": security.MarkAuthoritative,
            "holding_price": holding_security.Price,
            "holding_mark_as_of": holding_security.MarkAsOf,
            "holding_mark_source": holding_security.MarkSource,
            "holding_mark_authoritative": holding_security.MarkAuthoritative,
            "active_episodes": dict(self._active_episodes),
            "last_fill_episode_id": self._last_fill_episode_id,
            "reversal_info": self._reversal_info,
            "instrument_positions": {k: dict(v) for k, v in self._instrument_positions.items()},
            "realized_pnl": self._realized_pnl,
            "total_costs": self._total_costs,
            "injected_equity_capital": self._injected_equity_capital,
            "applied_ids": list(self._applied_corporate_action_ids),
            "applied_units": list(self._applied_corporate_action_units),
            "turnover": None if self._turnover_by_session is None else dict(self._turnover_by_session),
        }
        try:
            prev_qty = float(holding.Quantity) + sum(float(v) for v in alias_quantities.values())
            new_qty = float(next_quantity)
            fill_session = self._fill_trade_session(
                is_market=is_market,
                price_as_of=trade_session_price_as_of or price_as_of,
                filled_at=filled_at,
                fallback=(
                    self._session_clock()
                    if callable(getattr(self, "_session_clock", None))
                    else None
                ),
            )
            unit_ratio, unit_price_factor, unit_ref = (
                self._applied_unit_ratio(holding_symbol, fill_session)
                if execution_price is not None
                else (Fraction(1), 1.0, None)
            )
            booked_event_price: float | None = None
            unit_realized_extra = 0.0
            unit_avg_override: float | None = None
            unit_pre_target: dict[str, float] | None = None
            pre_frame = (
                self._late_fill_pre_frame(holding_symbol, fill_session, prev_qty)
                if unit_ratio != 1 and execution_price is not None else None
            )
            eq_pos_for_unit = None
            if pre_frame is not None:
                eq_pos_for_unit = self._instrument_positions.get(
                    (self._resolve_persona_binding_id(),
                     self._normalise_underlying_symbol(holding_symbol, self._current_signal_metadata),
                     f"eq:{self._normalise_underlying_symbol(holding_symbol, self._current_signal_metadata)}")
                )
                pre_unit, pre_q = pre_frame
                if (
                    eq_pos_for_unit is None or pre_q <= 0 or pre_q + (new_qty - prev_qty) < -1e-9
                    or float(pre_unit["price_factor"]) <= 0
                ):
                    pre_frame = None
            if pre_frame is not None:
                # Re-derive the fill as if it had been booked before the action:
                # fill in the session's units on the pre-action holding, then the
                # action on what is left (whole shares, remainder as cash in lieu).
                pre_unit, pre_q = pre_frame
                d_pre = new_qty - prev_qty
                r_unit = Fraction(
                    int(pre_unit["quantity_factor_numerator"]), int(pre_unit["quantity_factor_denominator"])
                )
                pf = float(pre_unit["price_factor"])
                ref_px = float(pre_unit.get("reference_price") or 0.0)
                p_exec = float(execution_price)
                c0 = float(eq_pos_for_unit.get("average_entry_price") or 0.0) / pf
                new_pre = pre_q + d_pre
                if abs(new_pre) <= 1e-9:
                    new_pre = 0.0
                _x, old_post, old_rem = compute_corporate_action_quantity(pre_q, r_unit)
                _x, new_post, new_rem = compute_corporate_action_quantity(new_pre, r_unit)
                lieu_old = float(old_rem) * ref_px
                lieu_new = float(new_rem) * ref_px
                if d_pre > 0:
                    fill_real = 0.0
                    c_pre_next = (pre_q * c0 + d_pre * p_exec) / new_pre
                else:
                    fill_real = abs(d_pre) * (p_exec - c0)
                    c_pre_next = c0 if new_pre > 0 else 0.0
                c_post_next = c_pre_next * pf if new_post > 0 else 0.0
                act_new = lieu_new + new_post * c_post_next - new_pre * c_pre_next
                act_old = lieu_old + old_post * c0 * pf - pre_q * c0
                unit_pre_target = {
                    "realized": fill_real + act_new - act_old,
                    "pre_quantity": new_pre,
                }
                booked_event_price = p_exec
                execution_price = p_exec * pf
                unit_avg_override = c_post_next
                next_cash = next_cash + lieu_new - lieu_old
                new_qty = prev_qty + (new_post - old_post)
                next_quantity = new_qty
            elif unit_ratio != 1:
                # The book already applied an action whose ex-date is after this
                # fill's trade session: book the fill in post-action units.
                # Same cash; quantity x ratio, price x price factor. A reverse
                # split is scaled the same way (no zero-quantity shortcut).
                delta_units = new_qty - prev_qty
                _exact, scaled, rem = compute_corporate_action_quantity(delta_units, unit_ratio)
                lieu = float(rem) * float(unit_ref or 0.0) if delta_units > 0 else 0.0
                booked_event_price = float(execution_price)
                execution_price = booked_event_price * unit_price_factor
                # What the cash paid/received no longer buys in whole shares is
                # booked as realized pnl so the ledger still reconciles.
                unit_realized_extra = lieu - (
                    delta_units * booked_event_price - scaled * execution_price
                )
                next_cash = next_cash + lieu
                new_qty = prev_qty + scaled
                if abs(new_qty) <= 1e-9:
                    new_qty = 0.0
                next_quantity = new_qty
            self._advance_episode_state(holding_symbol, prev_qty, new_qty)

            eff_price = float(
                execution_price if execution_price is not None else security.Price
            )
            pre_entry_price = (
                float(holding_security.Price)
                if (
                    math.isfinite(float(holding_security.Price))
                    and float(holding_security.Price) > 0
                )
                else eff_price
            )
            binding_id = self._resolve_persona_binding_id()
            norm_u = self._normalise_underlying_symbol(
                holding_symbol, self._current_signal_metadata
            )
            eq_inst_id = f"eq:{norm_u}"
            eq_key = (binding_id, norm_u, eq_inst_id)
            eq_pos = self._instrument_positions.get(eq_key)
            if eq_pos is None and abs(prev_qty) > 1e-12:
                eq_pos = {
                    "persona_binding_id": binding_id,
                    "normalised_underlying": norm_u,
                    "instrument_id": eq_inst_id,
                    "symbol": holding_symbol,
                    "kind": "cash_share",
                    "contract": None,
                    "contract_month": None,
                    "quantity": prev_qty,
                    "multiplier": 1.0,
                    "average_entry_price": pre_entry_price,
                    "mark_price": pre_entry_price,
                    "initial_margin_reserved": 0.0,
                    "maintenance_margin_required": 0.0,
                    "unrealized_pnl": 0.0,
                    "realized_pnl": 0.0,
                    "costs": 0.0,
                    "status": "open",
                }
                self._instrument_positions[eq_key] = eq_pos
                pre_snap = self.ledger_reconciliation_snapshot()
                pre_gap = (pre_snap["equity"] - pre_snap["initial_cash"]) - (
                    pre_snap["realized_pnl"] + pre_snap["unrealized_pnl"] - pre_snap["costs"]
                )
                if not math.isclose(pre_gap, 0.0, rel_tol=0.0, abs_tol=1e-9):
                    self._injected_equity_capital += pre_gap
            elif eq_pos is not None and not math.isclose(
                float(eq_pos.get("quantity", 0.0)), prev_qty, rel_tol=0.0, abs_tol=1e-9
            ):
                eq_pos["quantity"] = prev_qty
                if abs(prev_qty) > 1e-12 and float(eq_pos.get("average_entry_price", 0.0)) <= 0:
                    eq_pos["average_entry_price"] = pre_entry_price
                eq_pos["mark_price"] = pre_entry_price
                pre_snap = self.ledger_reconciliation_snapshot()
                pre_gap = (pre_snap["equity"] - pre_snap["initial_cash"]) - (
                    pre_snap["realized_pnl"] + pre_snap["unrealized_pnl"] - pre_snap["costs"]
                )
                if not math.isclose(pre_gap, 0.0, rel_tol=0.0, abs_tol=1e-9):
                    self._injected_equity_capital += pre_gap

            u_eq = new_qty - prev_qty
            avg_prev_eq = float(eq_pos.get("average_entry_price", 0.0)) if eq_pos else 0.0
            if abs(prev_qty) <= 1e-12 or (prev_qty > 0 and u_eq > 0) or (prev_qty < 0 and u_eq < 0):
                realized_delta_eq = 0.0
                avg_next_eq = (
                    (abs(prev_qty) * avg_prev_eq + abs(u_eq) * eff_price) / abs(new_qty)
                    if abs(new_qty) > 1e-12
                    else 0.0
                )
            elif abs(u_eq) <= abs(prev_qty) + 1e-12:
                closed_c = min(abs(prev_qty), abs(u_eq))
                sign_prev = 1.0 if prev_qty > 0 else -1.0
                realized_delta_eq = closed_c * (eff_price - avg_prev_eq) * sign_prev
                avg_next_eq = avg_prev_eq if abs(new_qty) > 1e-12 else 0.0
            else:
                closed_c = abs(prev_qty)
                sign_prev = 1.0 if prev_qty > 0 else -1.0
                realized_delta_eq = closed_c * (eff_price - avg_prev_eq) * sign_prev
                avg_next_eq = eff_price

            prev_opened_session = self._taiwan_session_date(
                eq_pos.get("opened_session") if eq_pos else None
            )
            prev_last_fill_session = self._taiwan_session_date(
                eq_pos.get("last_fill_session") if eq_pos else None
            )
            if abs(new_qty) <= 1e-12:
                next_opened_session = None
                next_last_fill_session = None
            elif abs(prev_qty) <= 1e-12 or (prev_qty > 0 and new_qty < 0) or (prev_qty < 0 and new_qty > 0):
                next_opened_session = fill_session
                next_last_fill_session = fill_session
            else:
                if prev_opened_session and fill_session:
                    next_opened_session = min(prev_opened_session, fill_session)
                else:
                    # Preserve None when an existing open legacy position lacked opened_session
                    # so a later fill never masquerades as the position's original opening date.
                    next_opened_session = prev_opened_session
                if prev_last_fill_session and fill_session:
                    next_last_fill_session = max(prev_last_fill_session, fill_session)
                else:
                    next_last_fill_session = fill_session or prev_last_fill_session

            eq_record = dict(eq_pos or {})
            eq_record.update(
                {
                    "persona_binding_id": binding_id,
                    "normalised_underlying": norm_u,
                    "instrument_id": eq_inst_id,
                    "symbol": holding_symbol,
                    "kind": "cash_share",
                    "contract": None,
                    "contract_month": None,
                    "quantity": new_qty,
                    "multiplier": 1.0,
                    "average_entry_price": avg_next_eq,
                    "mark_price": eff_price,
                    "mark_as_of": price_as_of,
                    "mark_source": price_source,
                    "opened_session": next_opened_session,
                    "last_fill_session": next_last_fill_session,
                    "initial_margin_reserved": 0.0,
                    "maintenance_margin_required": 0.0,
                    "unrealized_pnl": 0.0,
                    "realized_pnl": float(eq_record.get("realized_pnl", 0.0)) + realized_delta_eq,
                    "costs": float(eq_record.get("costs", 0.0)) + float(cost_delta),
                    "status": "open" if abs(new_qty) > 1e-12 else "closed",
                }
            )
            if unit_pre_target is not None:
                unit_realized_extra = unit_pre_target["realized"] - realized_delta_eq
                if unit_avg_override is not None:
                    eq_record["average_entry_price"] = unit_avg_override
            if unit_realized_extra:
                eq_record["realized_pnl"] = float(eq_record["realized_pnl"]) + unit_realized_extra
            self._instrument_positions[eq_key] = eq_record
            self._realized_pnl += realized_delta_eq + unit_realized_extra
            self._total_costs += float(cost_delta)

            if execution_price is not None:
                self.SetSecurityPrice(
                    symbol,
                    execution_price,
                    as_of=price_as_of,
                    source=price_source,
                    authoritative=False,
                )
                if holding_symbol != symbol:
                    self.SetSecurityPrice(
                        holding_symbol,
                        execution_price,
                        as_of=price_as_of,
                        source=price_source,
                        authoritative=False,
                    )
            for alias_sym in alias_quantities:
                self.Portfolio[alias_sym].Quantity = 0.0
            holding.Quantity = next_quantity
            self._cash = next_cash
            if unit_pre_target is not None and pre_frame is not None:
                kept_pre = {
                    **dict(pre_frame[0].get("pre_quantities") or {}),
                    f"eq:{norm_u}": unit_pre_target["pre_quantity"],
                }
                self._applied_corporate_action_units = [
                    {**u, "pre_quantities": kept_pre} if u is pre_frame[0] else u
                    for u in self._applied_corporate_action_units
                ]
            if unit_ratio != 1 and abs(new_qty) <= 1e-12 and not any(
                abs(float(pos.get("quantity") or 0.0)) > 1e-12
                and symbol_matches_corporate_action(pos.get("symbol"), {"symbol": holding_symbol})
                for key, pos in self._instrument_positions.items()
                if key != eq_key
            ):
                # The late fill closed the symbol: the action no longer applies to
                # anything held, exactly as when the fill had been booked first.
                gone = {
                    str(u.get("action_id")) for u in self._applied_corporate_action_units
                    if str(u.get("effective_date") or "") > str(fill_session or "")
                    and symbol_matches_corporate_action(holding_symbol, u)
                }
                self._applied_corporate_action_ids = [
                    i for i in self._applied_corporate_action_ids if i not in gone
                ]
                self._applied_corporate_action_units = [
                    u for u in self._applied_corporate_action_units
                    if str(u.get("action_id")) not in gone
                ]
            prev_hist_len = len(self._ledger_fill_history)
            self._note_turnover(fill_session, abs(u_eq) * eff_price)
            self._ledger_fill_history.append(
                {
                    "symbol": holding_symbol,
                    "underlying": norm_u,
                    "instrument_id": eq_inst_id,
                    "quantity": abs(u_eq),
                    "multiplier": 1.0,
                    "fill_price": eff_price,
                    "notional": abs(u_eq) * eff_price,
                    "trade_date": str(
                        self._current_signal_metadata.get("as_of_trading_day")
                        or self._current_signal_metadata.get("trade_date")
                        or price_as_of
                        or _iso_now()
                    )[:10],
                    "filled_at": _iso_now(),
                }
            )
            if len(self._ledger_fill_history) > 256:
                self._ledger_fill_history = self._ledger_fill_history[-256:]
            try:
                self._record_fill(filled_at=filled_at)
            except Exception:
                self._ledger_fill_history = self._ledger_fill_history[:prev_hist_len]
                raise
            self.assert_ledger_reconciliation()
            self._last_commit_event_price = (
                (holding_symbol, self._fill_count, booked_event_price)
                if booked_event_price is not None
                else None
            )
            return float(new_qty)
        except Exception:
            holding.Quantity = checkpoint["quantity"]
            for alias_sym, alias_qty in checkpoint["alias_quantities"].items():
                self.Portfolio[alias_sym].Quantity = alias_qty
            self._cash = checkpoint["cash"]
            self._fill_count = checkpoint["fill_count"]
            self._first_fill_at = checkpoint["first_fill_at"]
            self._last_fill_at = checkpoint["last_fill_at"]
            security.Price = checkpoint["price"]
            security.MarkAsOf = checkpoint["mark_as_of"]
            security.MarkSource = checkpoint["mark_source"]
            security.MarkAuthoritative = checkpoint["mark_authoritative"]
            holding_security.Price = checkpoint["holding_price"]
            holding_security.MarkAsOf = checkpoint["holding_mark_as_of"]
            holding_security.MarkSource = checkpoint["holding_mark_source"]
            holding_security.MarkAuthoritative = checkpoint["holding_mark_authoritative"]
            self._active_episodes = dict(checkpoint["active_episodes"])
            self._last_fill_episode_id = checkpoint["last_fill_episode_id"]
            self._reversal_info = checkpoint["reversal_info"]
            self._instrument_positions = checkpoint["instrument_positions"]
            self._realized_pnl = checkpoint["realized_pnl"]
            self._total_costs = checkpoint["total_costs"]
            self._injected_equity_capital = checkpoint["injected_equity_capital"]
            self._applied_corporate_action_ids = checkpoint["applied_ids"]
            self._applied_corporate_action_units = checkpoint["applied_units"]
            self._turnover_by_session = checkpoint["turnover"]
            raise

    def _load_state(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            payload = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("paper performance ledger must be an object")
            if payload.get("schema_version") != "paper_performance_ledger.v1":
                raise ValueError("unsupported paper performance ledger schema")
            initial_cash = _finite_float(
                payload["initial_cash"],
                field="paper performance ledger initial_cash",
                positive=True,
            )
            cash = _finite_float(
                payload["cash"],
                field="paper performance ledger cash",
            )
            raw_fill_count = payload["fill_count"]
            if isinstance(raw_fill_count, bool) or not isinstance(raw_fill_count, int):
                raise ValueError("paper performance ledger fill_count must be an integer")
            fill_count = raw_fill_count
            if fill_count < 0:
                raise ValueError("paper performance ledger fill_count must be non-negative")
            holdings = payload.get("holdings")
            if not isinstance(holdings, dict):
                raise ValueError("paper performance ledger holdings must be an object")
            restored: dict[str, _Holding] = {}
            for symbol, raw_quantity in holdings.items():
                if not isinstance(symbol, str) or not symbol.strip():
                    raise ValueError("paper performance ledger contains an empty symbol")
                normalized_symbol = symbol.strip()
                quantity = _finite_float(
                    raw_quantity,
                    field=f"paper performance ledger quantity for {normalized_symbol}",
                )
                if quantity == 0:
                    raise ValueError(
                        f"paper performance ledger stores zero quantity for {normalized_symbol}"
                    )
                if normalized_symbol in restored:
                    raise ValueError(
                        f"paper performance ledger contains duplicate symbol {normalized_symbol}"
                    )
                restored[normalized_symbol] = _Holding(quantity)
            execution_prices = payload.get("execution_prices", {})
            if not isinstance(execution_prices, dict):
                raise ValueError("paper performance ledger execution_prices must be an object")
            restored_prices: dict[str, float] = {}
            for symbol, raw_price in execution_prices.items():
                if not isinstance(symbol, str) or not symbol.strip():
                    raise ValueError(
                        "paper performance ledger execution_prices contains an empty symbol"
                    )
                normalized_symbol = symbol.strip()
                price = _finite_float(
                    raw_price,
                    field=f"paper performance ledger execution price for {normalized_symbol}",
                    positive=True,
                )
                if normalized_symbol in restored_prices:
                    raise ValueError(
                        "paper performance ledger execution_prices contains duplicate symbol "
                        f"{normalized_symbol}"
                    )
                restored_prices[normalized_symbol] = price

            ledger_started_at, ledger_started_dt = _parse_ledger_timestamp(
                payload.get("ledger_started_at"),
                field="ledger_started_at",
            )
            first_fill_at_raw = payload.get("first_fill_at")
            last_fill_at_raw = payload.get("last_fill_at")
            binding_value = payload.get("binding_id")
            if binding_value is not None and not isinstance(binding_value, str):
                raise ValueError("paper performance ledger binding_id must be a string")
            normalized_binding_id = str(binding_value or "").strip()

            raw_instrument_positions = payload.get("instrument_positions")
            restored_instrument_positions: dict[tuple[str, str, str], dict[str, Any]] = {}
            open_futures_count = 0
            if raw_instrument_positions is not None:
                if not isinstance(raw_instrument_positions, list):
                    raise ValueError("paper performance ledger instrument_positions must be a list")
                for raw_pos in raw_instrument_positions:
                    if not isinstance(raw_pos, dict):
                        raise ValueError("paper performance ledger instrument_position entry must be an object")
                    json.dumps(raw_pos, allow_nan=False)
                    inst_id = str(raw_pos.get("instrument_id") or "").strip()
                    norm_u = str(raw_pos.get("normalised_underlying") or "").strip()
                    if not inst_id or not norm_u:
                        raise ValueError("paper performance ledger instrument_position lacks instrument_id or normalised_underlying")
                    b_id = str(raw_pos.get("persona_binding_id") or normalized_binding_id or "default").strip()
                    rec = dict(raw_pos)
                    rec["persona_binding_id"] = b_id
                    rec["normalised_underlying"] = norm_u
                    rec["instrument_id"] = inst_id
                    qty_val = _finite_float(rec.get("quantity", 0.0), field=f"instrument_position quantity for {inst_id}")
                    rec["quantity"] = qty_val
                    mark_val = _finite_float(rec.get("mark_price", 0.0), field=f"instrument_position mark_price for {inst_id}")
                    rec["mark_price"] = mark_val
                    if rec.get("kind") == "stock_future" and abs(qty_val) > 1e-12:
                        open_futures_count += 1
                    if mark_val > 0 and inst_id not in restored_prices:
                        restored_prices[inst_id] = mark_val
                    restored_instrument_positions[(b_id, norm_u, inst_id)] = rec

            restored_realized_pnl = _finite_float(
                payload.get("realized_pnl", 0.0),
                field="paper performance ledger realized_pnl",
            )
            restored_total_costs = _finite_float(
                payload.get("total_costs", 0.0),
                field="paper performance ledger total_costs",
            )
            restored_injected_equity = _finite_float(
                payload.get("injected_equity_capital", 0.0),
                field="paper performance ledger injected_equity_capital",
            )
            raw_margin_call_active = payload.get("margin_call_active", False)
            if not isinstance(raw_margin_call_active, bool):
                raise ValueError("paper performance ledger margin_call_active must be a boolean")
            raw_margin_call_since = payload.get("margin_call_since")
            if raw_margin_call_since is not None and not isinstance(raw_margin_call_since, str):
                raise ValueError("paper performance ledger margin_call_since must be a string or null")
            raw_last_futures_mark = payload.get("last_futures_mark_session_date")
            if raw_last_futures_mark is not None and not isinstance(raw_last_futures_mark, str):
                raise ValueError("paper performance ledger last_futures_mark_session_date must be a string or null")
            raw_settled_contracts = payload.get("settled_futures_contracts", [])
            if not isinstance(raw_settled_contracts, list) or not all(
                isinstance(item, str) for item in raw_settled_contracts
            ):
                raise ValueError("paper performance ledger settled_futures_contracts must be a list of strings")
            raw_applied_ca_ids = payload.get("applied_corporate_action_ids", [])
            if not isinstance(raw_applied_ca_ids, list) or not all(
                isinstance(item, str) and item.strip() for item in raw_applied_ca_ids
            ):
                raise ValueError("paper performance ledger applied_corporate_action_ids must be a list of strings")
            if len(set(raw_applied_ca_ids)) != len(raw_applied_ca_ids):
                raise ValueError("paper performance ledger applied_corporate_action_ids contains duplicates")
            raw_ca_units = payload.get("applied_corporate_action_units", [])
            if not isinstance(raw_ca_units, list) or not all(
                isinstance(item, dict) for item in raw_ca_units
            ):
                raise ValueError("paper performance ledger applied_corporate_action_units must be a list of objects")
            raw_ca_refusals = payload.get("corporate_action_refusals", [])
            if not isinstance(raw_ca_refusals, list) or not all(
                isinstance(item, dict) for item in raw_ca_refusals
            ):
                raise ValueError("paper performance ledger corporate_action_refusals must be a list of objects")
            json.dumps(raw_ca_refusals, allow_nan=False)

            if fill_count == 0:
                if first_fill_at_raw is not None or last_fill_at_raw is not None:
                    raise ValueError(
                        "paper performance ledger without fills must not have fill timestamps"
                    )
                if restored or open_futures_count > 0:
                    raise ValueError(
                        "paper performance ledger without fills cannot contain holdings"
                    )
                if not math.isclose(
                    cash,
                    initial_cash + restored_realized_pnl - restored_total_costs,
                    rel_tol=0.0,
                    abs_tol=1e-9,
                ):
                    raise ValueError(
                        "paper performance ledger without fills must retain initial cash"
                    )
                first_fill_at = None
                last_fill_at = None
            else:
                first_fill_at, first_fill_dt = _parse_ledger_timestamp(
                    first_fill_at_raw,
                    field="first_fill_at",
                )
                last_fill_at, last_fill_dt = _parse_ledger_timestamp(
                    last_fill_at_raw,
                    field="last_fill_at",
                )
                if ledger_started_dt > first_fill_dt:
                    raise ValueError(
                        "paper performance ledger ledger_started_at is after first_fill_at"
                    )
                if first_fill_dt > last_fill_dt:
                    raise ValueError(
                        "paper performance ledger first_fill_at is after last_fill_at"
                    )
                missing_execution_prices = sorted(set(restored) - set(restored_prices))
                if missing_execution_prices:
                    raise ValueError(
                        "paper performance ledger holdings lack execution prices: "
                        f"{missing_execution_prices}"
                    )
                if len(restored) + open_futures_count > fill_count:
                    raise ValueError(
                        "paper performance ledger has more open symbols than recorded fills"
                    )

            if raw_instrument_positions is None and (restored or fill_count > 0):
                b_id_legacy = normalized_binding_id or "default"
                legacy_mv = 0.0
                for sym, holding_obj in restored.items():
                    qty_val = float(holding_obj.Quantity)
                    px_val = float(restored_prices.get(sym, 0.0))
                    legacy_mv += qty_val * px_val
                    norm_u = self._normalise_underlying_symbol(sym)
                    eq_inst_id = f"eq:{norm_u}"
                    restored_instrument_positions[(b_id_legacy, norm_u, eq_inst_id)] = {
                        "persona_binding_id": b_id_legacy,
                        "normalised_underlying": norm_u,
                        "instrument_id": eq_inst_id,
                        "symbol": sym,
                        "kind": "cash_share",
                        "contract": None,
                        "contract_month": None,
                        "quantity": qty_val,
                        "multiplier": 1.0,
                        "average_entry_price": px_val,
                        "mark_price": px_val,
                        "initial_margin_reserved": 0.0,
                        "maintenance_margin_required": 0.0,
                        "unrealized_pnl": 0.0,
                        "realized_pnl": 0.0,
                        "costs": 0.0,
                        "status": "open" if abs(qty_val) > 1e-12 else "closed",
                    }
                if "realized_pnl" not in payload and "injected_equity_capital" not in payload:
                    restored_realized_pnl = (cash + legacy_mv) - initial_cash

            performance_window = payload.get("performance_window", {})
            if not isinstance(performance_window, dict):
                raise ValueError("paper performance window must be an object")
            # Reject Python's permissive NaN/Infinity JSON extensions anywhere
            # in the persisted auxiliary state before mutating the live ledger.
            json.dumps(performance_window, allow_nan=False)

            pending_performance_pair = payload.get("pending_performance_pair")
            if pending_performance_pair is not None:
                if not normalized_binding_id:
                    raise ValueError("pending performance pair requires ledger binding identity")
                if not isinstance(pending_performance_pair, dict):
                    raise ValueError("pending performance pair must be an object")
                pending_performance_pair = self._validated_performance_pair(
                    pending_performance_pair,
                    binding_id=normalized_binding_id,
                )

            raw_pending_publications = payload.get("pending_fill_publications", [])
            if not isinstance(raw_pending_publications, list):
                raise ValueError("pending fill publications must be a list")
            restored_publications: list[dict[str, Any]] = []
            for record in raw_pending_publications:
                if (
                    not isinstance(record, dict)
                    or not isinstance(record.get("event_id"), str)
                    or record.get("event_type")
                    not in {"paper_fill_simulated", CORPORATE_ACTION_ADJUSTED_EVENT_TYPE}
                ):
                    raise ValueError("pending fill publication record is malformed")
                restored_publications.append(json.loads(json.dumps(record, allow_nan=False)))

            raw_open_episodes = payload.get("open_episodes")
            restored_episodes: dict[str, str] = {}
            if raw_open_episodes is not None:
                if not isinstance(raw_open_episodes, dict):
                    raise ValueError("paper performance ledger open_episodes must be an object")
                for symbol, ep_id in raw_open_episodes.items():
                    if not isinstance(symbol, str) or not symbol.strip():
                        raise ValueError("paper performance ledger open_episodes contains an empty symbol")
                    if not isinstance(ep_id, str) or not ep_id.strip():
                        raise ValueError("paper performance ledger open_episodes contains an empty episode id")
                    normalized_symbol = symbol.strip()
                    open_instrument_ids = {
                        inst for (_b, _u, inst), rec in restored_instrument_positions.items()
                        if abs(float(rec.get("quantity", 0.0))) > 1e-12
                    }
                    if normalized_symbol in restored or normalized_symbol in open_instrument_ids:
                        restored_episodes[normalized_symbol] = ep_id.strip()

            restored_ladder = self._validated_drawdown_ladder(payload.get("drawdown_ladder"))
            raw_revision = payload.get("ledger_revision")
            if raw_revision is not None and (
                isinstance(raw_revision, bool) or not isinstance(raw_revision, int) or raw_revision < 0
            ):
                raise ValueError("paper performance ledger ledger_revision must be a non-negative integer")
            raw_turnover = payload.get("turnover_by_session")
            restored_turnover: dict[str, float] | None = None
            if raw_turnover is not None:
                if not isinstance(raw_turnover, dict) or len(raw_turnover) > LEDGER_TURNOVER_SESSION_KEEP:
                    raise ValueError("paper performance ledger turnover_by_session must be an object")
                restored_turnover = {}
                for session, value in raw_turnover.items():
                    if (
                        self._taiwan_session_date(session) != session or len(session) != 10
                        or isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or value < 0
                    ):
                        raise ValueError("paper performance ledger turnover_by_session is invalid")
                    restored_turnover[session] = float(value)
            self._drawdown_ladder = restored_ladder
            self._initial_cash = initial_cash
            self._starting_cash_resolved = True
            self._cash = cash
            self.Portfolio = restored
            self._instrument_positions = restored_instrument_positions
            self._realized_pnl = restored_realized_pnl
            self._total_costs = restored_total_costs
            self._injected_equity_capital = restored_injected_equity
            self._margin_call_active = bool(raw_margin_call_active)
            self._margin_call_since = str(raw_margin_call_since).strip() if raw_margin_call_since else None
            self._last_futures_mark_session_date = (
                str(raw_last_futures_mark).strip() if raw_last_futures_mark else None
            )
            raw_mark_diag = payload.get("futures_mark_diagnostic")
            if raw_mark_diag is not None:
                if not isinstance(raw_mark_diag, dict):
                    raise ValueError("paper performance ledger futures_mark_diagnostic must be an object or null")
                json.dumps(raw_mark_diag, allow_nan=False)
                self._last_futures_mark_diagnostic = dict(raw_mark_diag)
            else:
                self._last_futures_mark_diagnostic = None
            self._settled_futures_contracts = set(raw_settled_contracts)
            self._applied_corporate_action_ids = [str(item).strip() for item in raw_applied_ca_ids]
            self._applied_corporate_action_units = [
                dict(item) for item in raw_ca_units
            ][-_APPLIED_CORPORATE_ACTION_UNITS_CAP:]
            self._corporate_action_refusals = [dict(item) for item in raw_ca_refusals]
            self._active_episodes = restored_episodes
            self.Securities = {}
            for symbol, price in restored_prices.items():
                # Restored fill/execution prices are deliberately not
                # authoritative marks; source-ingest must refresh them.
                self._security(symbol).Price = price
            self._fill_count = fill_count
            self._last_fill_at = last_fill_at
            self._first_fill_at = first_fill_at
            self._ledger_started_at = ledger_started_at
            self._performance_window_state = dict(performance_window)
            self._pending_performance_pair = pending_performance_pair
            self._pending_fill_publications = restored_publications
            self._performance_binding_id = normalized_binding_id or None
            if "paper_account" in payload:
                account = payload["paper_account"]
                lineage = payload.get("binding_lineage")
                if (not isinstance(account, dict) or paper_account_identity(account) != account
                        or not isinstance(lineage, list) or not lineage or len(lineage) > 4096
                        or not all(isinstance(item, str) and item for item in lineage)
                        or len(set(lineage)) != len(lineage)
                        or lineage[-1] != normalized_binding_id):
                    raise ValueError("paper_account_ledger_metadata_invalid")
                self._paper_account = dict(account)
                self._binding_lineage = list(lineage)
                self._fill_replay = payload.get("fill_replay")
            self._turnover_by_session = restored_turnover
            self._ledger_revision = raw_revision
            self._published_book = (
                {**ledger_book_from_state(self._persist_payload()), "ledger_revision": raw_revision}
                if raw_revision is not None else None
            )
            if self._performance_binding_id is None:
                self._loaded_state_missing_binding_id = True
                self._state_binding_error = (
                    "loaded performance ledger is missing binding identity"
                )
            self._state_error = None
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            self._state_error = f"{type(exc).__name__}: {exc}"
            self._state_load_error = self._state_error

    def _persist_state(self) -> bool:
        if not self._starting_cash_resolved:
            return True  # nothing to record before the starting cash is known
        if self._state_path is None:
            self._publish_book(self._persist_payload())
            return True
        if self._state_load_error:
            # Never replace a ledger that failed validation during load.  The
            # operator needs the original bytes for diagnosis/recovery.
            self._state_error = self._state_load_error
            return False
        payload = self._persist_payload()
        book = ledger_book_from_state(payload)
        revision = self._next_ledger_revision(book)
        if revision is not None:
            payload["ledger_revision"] = revision
        elif self._ledger_revision is not None:
            payload["ledger_revision"] = self._ledger_revision
        try:
            serialized = json.dumps(payload, sort_keys=True, allow_nan=False)
            if self._paper_account is not None and len(serialized.encode('utf-8')) > 8 * 1024 * 1024:
                raise ValueError('paper_account_ledger_byte_limit')
            atomic_write_text(self._state_path, serialized)
            self._state_error = None
        except (OSError, TypeError, ValueError) as exc:
            self._state_error = f"{type(exc).__name__}: {exc}"
            return False
        self._ledger_revision = payload.get("ledger_revision")
        self._published_book = {**book, "ledger_revision": self._ledger_revision}
        return True

    def _next_ledger_revision(self, book: Mapping[str, Any]) -> int | None:
        """New revision when the book differs from the saved one, else None (keep)."""
        saved = self._published_book
        if saved is not None and {k: v for k, v in saved.items() if k != "ledger_revision"} == dict(book):
            return None
        return max((self._ledger_revision or 0) + 1, int(time.time() * 1000))

    def _publish_book(self, payload: Mapping[str, Any]) -> None:
        book = ledger_book_from_state(payload)
        revision = self._next_ledger_revision(book)
        if revision is not None:
            self._ledger_revision = revision
        self._published_book = {**book, "ledger_revision": self._ledger_revision}

    def _persist_payload(self) -> dict[str, Any]:
        payload = {
            "schema_version": "paper_performance_ledger.v1",
            "binding_id": self._performance_binding_id,
            "initial_cash": float(self._initial_cash),
            "cash": float(self._cash),
            "fill_count": int(self._fill_count),
            "ledger_started_at": self._ledger_started_at,
            "first_fill_at": self._first_fill_at,
            "last_fill_at": self._last_fill_at,
            "performance_window": self._performance_window_state,
            "pending_performance_pair": self._pending_performance_pair,
            "pending_fill_publications": self._pending_fill_publications,
            "holdings": {
                symbol: float(holding.Quantity)
                for symbol, holding in sorted(self.Portfolio.items())
                if abs(float(holding.Quantity)) > 1e-12
            },
            "open_episodes": {
                symbol: str(ep_id)
                for symbol, ep_id in sorted(self._active_episodes.items())
                if (
                    symbol in self.Portfolio
                    and abs(float(self.Portfolio[symbol].Quantity)) > 1e-12
                )
                or symbol in {
                    inst
                    for (_b, _u, inst), rec in self._instrument_positions.items()
                    if abs(float(rec.get("quantity", 0.0))) > 1e-12
                }
            },
            "execution_prices": {
                symbol: float(security.Price)
                for symbol, security in sorted(self.Securities.items())
                if math.isfinite(float(security.Price)) and float(security.Price) > 0
            },
            "instrument_positions": [
                dict(pos)
                for _key, pos in sorted(
                    self._instrument_positions.items(),
                    key=lambda item: item[0],
                )
            ],
            "realized_pnl": float(self._realized_pnl),
            "total_costs": float(self._total_costs),
            "injected_equity_capital": float(self._injected_equity_capital),
            "margin_call_active": bool(self._margin_call_active),
            "margin_call_since": self._margin_call_since,
            "last_futures_mark_session_date": self._last_futures_mark_session_date,
            "futures_mark_diagnostic": self._last_futures_mark_diagnostic,
            "settled_futures_contracts": sorted(self._settled_futures_contracts),
        }
        if self._turnover_by_session is not None:
            payload["turnover_by_session"] = dict(self._turnover_by_session)
        if self._drawdown_ladder is not None:
            payload["drawdown_ladder"] = dict(self._drawdown_ladder)
        if self._applied_corporate_action_ids:
            payload["applied_corporate_action_ids"] = list(self._applied_corporate_action_ids)
        if self._applied_corporate_action_units:
            payload["applied_corporate_action_units"] = list(self._applied_corporate_action_units)
        if self._corporate_action_refusals:
            payload["corporate_action_refusals"] = list(self._corporate_action_refusals)
        if self._paper_account is not None:
            payload.update(paper_account=self._paper_account, binding_lineage=list(self._binding_lineage),
                           fill_replay=self._fill_replay)
        return payload

    def open_bracket_orders(self) -> list[dict[str, Any]]:
        return [dict(order) for order in self._open_bracket_orders]

    @property
    def open_episodes(self) -> dict[str, str]:
        return dict(self._active_episodes)

    def pnl(self) -> float:
        portfolio_value = self._cash
        for symbol, holding in self.Portfolio.items():
            portfolio_value += holding.Quantity * self._security(symbol).Price
        for (_b_id, _norm_u, inst_id), pos in self._instrument_positions.items():
            if pos.get("kind") != "stock_future":
                continue
            qty = float(pos.get("quantity", 0.0))
            if abs(qty) <= 1e-12:
                continue
            m = float(pos.get("multiplier", 1.0))
            avg_entry = float(pos.get("average_entry_price", 0.0))
            sec_price = float(self._security(inst_id).Price)
            mark_p = sec_price if sec_price > 0 else float(pos.get("mark_price", avg_entry))
            portfolio_value += qty * m * (mark_p - avg_entry)
        return float(portfolio_value - self._initial_cash)



class SyntheticMarketData:
    """Opt-in deterministic synthetic price source for PAPER runtimes only.

    Paper fills are marked at the fill price, so without any market-data feed a
    position's PnL stays flat at 0 and the telemetry -> reconcile -> evolution
    feedback half never has a signal to react to. When
    ``PANTHEON_PAPER_SYNTHETIC_MARKET_DATA`` is enabled this nudges held-symbol
    prices along a bounded, deterministic path (anchored at each symbol's first
    observed price) so paper PnL moves and the right half lights up.

    Paper-only by construction: it only calls ``algo.SetSecurityPrice`` on the
    in-process simulated book. It never connects a broker, never touches a real
    market-data feed, and is never wired for canary/live.
    """

    def __init__(self, *, amplitude: float = 0.05, freq: float = 0.5) -> None:
        self._amplitude = float(amplitude)
        self._freq = float(freq)
        self._step = 0
        self._anchor: dict[str, float] = {}

    @staticmethod
    def _phase_offset(symbol: str) -> float:
        return (sum(ord(c) for c in symbol) % 360) * math.pi / 180.0

    def advance(self, algo: Any) -> dict[str, float]:
        """Move every held symbol's price one bounded step; return new prices."""
        self._step += 1
        updated: dict[str, float] = {}
        portfolio = getattr(algo, "Portfolio", {}) or {}
        for symbol in list(portfolio.keys()):
            try:
                current = float(algo._security(symbol).Price)
            except Exception:  # noqa: BLE001
                current = 100.0
            anchor = self._anchor.setdefault(symbol, current if current else 100.0)
            price = round(
                anchor * (1.0 + self._amplitude * math.sin(self._step * self._freq + self._phase_offset(symbol))),
                4,
            )
            try:
                algo.SetSecurityPrice(
                    symbol,
                    price,
                    as_of=_iso_now(),
                    source="synthetic_market_data",
                    authoritative=False,
                )
            except TypeError:
                # Compatibility for the deliberately tiny fake used by the
                # isolated synthetic-source unit tests.  Canonical runtime
                # valuation never treats this source as authoritative.
                algo.SetSecurityPrice(symbol, price)
            updated[symbol] = price
        return updated


class RuntimeBindingResolver:
    """Resolve the current binding context for this runtime id."""

    def __init__(
        self,
        client: RuntimeManagerClient,
        runtime_id: str | None,
        runtime_context: PantheonRuntimeContext | None = None,
        runtime_binding_id: str | None = None,
    ) -> None:
        self._client = client
        self._runtime_id = runtime_id
        self._runtime_binding_id = str(
            runtime_binding_id
            or (
                runtime_context.runtime_binding_id
                if runtime_context is not None
                else ""
            )
            or ""
        ).strip()
        self._context_binding = (
            _binding_from_runtime_context(runtime_context) if runtime_context is not None else None
        )
        self._cached_binding: dict[str, Any] | None = (
            dict(self._context_binding) if self._context_binding is not None else None
        )
        self._binding_source: str | None = "runtime_context" if self._cached_binding else None
        self._last_sync_at: str | None = None
        self._last_error: str | None = None

    def resolve(self) -> dict[str, Any] | None:
        if not self._runtime_id:
            return None
        try:
            bindings = self._client.list_all()
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{type(exc).__name__}: {exc}"
            log.warning("runtime-manager binding lookup failed: %s", exc)
            return self._cached_binding

        statuses = {"active": 0, "paused": 1, "pending_pause": 2, "failed": 3, "retired": 4}
        matches = [
            binding
            for binding in bindings
            if binding.get("runtime_id") == self._runtime_id
        ]
        if self._runtime_binding_id:
            exact_matches = [
                binding
                for binding in matches
                if str(
                    binding.get("binding_id")
                    or binding.get("runtime_binding_id")
                    or ""
                ).strip()
                == self._runtime_binding_id
            ]
            if exact_matches:
                matches = exact_matches
            elif self._context_binding is not None:
                self._cached_binding = dict(self._context_binding)
                self._binding_source = "runtime_context"
                self._last_sync_at = _iso_now()
                self._last_error = None
                return self._cached_binding
            else:
                self._cached_binding = None
                self._binding_source = None
                self._last_sync_at = _iso_now()
                self._last_error = (
                    "runtime binding lookup found no exact binding_id "
                    f"{self._runtime_binding_id!r} for runtime_id "
                    f"{self._runtime_id!r}"
                )
                return None
        if not matches:
            self._cached_binding = dict(self._context_binding) if self._context_binding else None
            self._binding_source = "runtime_context" if self._context_binding else None
            self._last_sync_at = _iso_now()
            self._last_error = None
            return self._cached_binding

        matches.sort(key=lambda item: statuses.get(str(item.get("status")), 99))
        self._cached_binding = matches[0]
        self._binding_source = "runtime_manager"
        self._last_sync_at = _iso_now()
        self._last_error = None
        return self._cached_binding

    def snapshot(self) -> dict[str, Any]:
        binding = self._cached_binding or {}
        return {
            "resolved": self._cached_binding is not None,
            "binding_id": binding.get("binding_id"),
            "status": binding.get("status"),
            "deployment_mode": binding.get("deployment_mode"),
            "capital_pool_id": binding.get("capital_pool_id"),
            "plan_id": binding.get("plan_id"),
            "artifact_id": binding.get("artifact_id"),
            "artifact_version": binding.get("artifact_version"),
            "persona_capital_binding_id": binding.get("persona_capital_binding_id"),
            "source": self._binding_source,
            "last_sync_at": self._last_sync_at,
            "last_error": self._last_error,
        }


class RuntimeTelemetryEmitter:
    """Emit paper-only canonical telemetry envelopes to the ingest surface."""

    def __init__(
        self,
        identity: RuntimeIdentity,
        binding_resolver: RuntimeBindingResolver,
        runtime_context: PantheonRuntimeContext | None = None,
    ) -> None:
        self._identity = identity
        self._binding_resolver = binding_resolver
        self._runtime_context = runtime_context
        self._url = str(self._identity.telemetry_url or os.getenv("PANTHEON_TELEMETRY_URL", "")).strip().rstrip("/")
        self._timeout = int(os.getenv("PANTHEON_TELEMETRY_TIMEOUT_SECONDS", "5"))
        self._service_token = os.getenv(
            "PANTHEON_TELEMETRY_SERVICE_TOKEN", ""
        ).strip()
        self._tenant_id = (
            os.getenv("PANTHEON_TENANT_ID", "default").strip() or "default"
        )
        self._enabled = bool(self._url)
        self._sent = 0
        self._failed = 0
        self._last_error: str | None = None
        self.last_delivery_lag_ms: float | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    def build_event(
        self,
        event_type: str,
        metrics: dict[str, Any],
        metadata: dict[str, Any] | None = None,
        *,
        event_id: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any] | None:
        """Build a schema-valid paper TelemetryEvent or return None on invariant failure."""
        binding = self._binding_resolver.resolve()
        if not binding:
            return self._fail_build("binding context unresolved")

        deployment_stage = str(
            binding.get("deployment_stage")
            or binding.get("deployment_mode")
            or self._identity.deployment_stage
            or self._identity.runtime_mode
            or "paper"
        ).strip().lower()
        if deployment_stage != "paper":
            return self._fail_build(
                f"paper runtime telemetry must use deployment_stage='paper', got {deployment_stage!r}"
            )

        binding_id = str(binding.get("binding_id") or binding.get("runtime_binding_id") or "")
        runtime_id = str(binding.get("runtime_id") or self._identity.runtime_id or "")
        capital_pool_id = str(binding.get("capital_pool_id") or "")
        artifact_id = str(binding.get("artifact_id") or "")
        artifact_version = str(binding.get("artifact_version") or "")
        plan_id = str(binding.get("plan_id") or binding.get("deployment_plan_id") or "")
        persona_capital_binding_id = str(binding.get("persona_capital_binding_id") or "")
        required = {
            "binding_id": binding_id,
            "runtime_id": runtime_id,
            "capital_pool_id": capital_pool_id,
            "artifact_id": artifact_id,
            "artifact_version": artifact_version,
            "plan_id": plan_id,
            "persona_capital_binding_id": persona_capital_binding_id,
        }
        missing = [key for key, value in required.items() if not value]
        if missing:
            return self._fail_build(f"binding context missing required fields: {missing}")

        supplied_metadata = dict(metadata or {})
        strategy_id = str(
            supplied_metadata.get("strategy_id")
            or os.getenv("PANTHEON_STRATEGY_ID")
            or (self._runtime_context.artifact.strategy_id if self._runtime_context else "")
            or artifact_id
            or "paper-runtime"
        )
        artifact_type = str(os.getenv("PANTHEON_ARTIFACT_TYPE", "execution_bundle"))
        event_metadata = self._base_metadata(binding)
        event_metadata.update(supplied_metadata)
        authority_refs = self._identity.authority_refs()
        persona_id = self._resolve_persona_id(binding, event_metadata)
        if persona_id:
            authority_refs["persona_id"] = persona_id
            event_metadata["persona_id"] = persona_id
        incoming_envelope = event_metadata.get("correlation_envelope")
        event_metrics = dict(metrics)
        metric_as_of: str | None = None
        if event_type == "pnl_snapshot":
            raw_as_of = event_metrics.pop("pnl_as_of", None)
            metric_as_of = str(raw_as_of) if raw_as_of not in (None, "") else None
        elif event_type == "drawdown_snapshot":
            raw_as_of = event_metrics.pop("drawdown_as_of", None)
            metric_as_of = str(raw_as_of) if raw_as_of not in (None, "") else None
        payload = {
            "event_id": event_id or str(uuid.uuid4()),
            "event_type": event_type,
            "created_at": created_at or _iso_now(),
            "execution_mode": "paper",
            "environment": deployment_stage,
            "deployment_stage": deployment_stage,
            "binding_id": binding_id,
            "runtime_id": runtime_id,
            "capital_pool_id": capital_pool_id,
            "artifact_id": artifact_id,
            "artifact_version": artifact_version,
            "plan_id": plan_id,
            "persona_capital_binding_id": persona_capital_binding_id,
            "authority_refs": authority_refs,
            "target": {
                "registry_id": artifact_id,
                "strategy_id": strategy_id,
                "artifact_version": artifact_version,
                "artifact_type": artifact_type,
                "promotion_state": "paper",
            },
            "metrics": event_metrics,
            "metadata": event_metadata,
        }
        if metric_as_of is not None:
            payload[f"{'pnl' if event_type == 'pnl_snapshot' else 'drawdown'}_as_of"] = metric_as_of
        lineage_ref = os.getenv("PANTHEON_LINEAGE_REF", "").strip()
        if lineage_ref:
            payload["target"]["lineage_ref"] = lineage_ref
        if self._identity.trace_id:
            payload["trace_id"] = self._identity.trace_id
        if isinstance(incoming_envelope, Mapping):
            try:
                outgoing_envelope = propagate_envelope(
                    incoming_envelope,
                    producer="execution.paper_runtime",
                    event_id=str(payload["event_id"]),
                    event_time=str(payload["created_at"]),
                )
            except CorrelationEnvelopeError as exc:
                return self._fail_build(f"invalid correlation envelope: {exc}")
            payload["correlation_envelope"] = outgoing_envelope
            payload["tenant_id"] = outgoing_envelope["tenant_id"]
            payload["journey_id"] = outgoing_envelope["journey_id"]
            payload["trace_id"] = outgoing_envelope["trace_id"]

        if event_type in _CANONICAL_LIFECYCLE_EVENT_TYPES and isinstance(
            payload.get("correlation_envelope"), Mapping
        ):
            run_id = str(event_metadata.get("run_id") or "").strip()
            signal_id = str(event_metadata.get("signal_id") or "").strip()
            raw_sequence = event_metadata.get("sequence_no")
            causal_parent_id = str(
                event_metadata.get("causal_parent_id") or ""
            ).strip()
            if isinstance(raw_sequence, bool) or not isinstance(raw_sequence, int):
                return self._fail_build(
                    "canonical lifecycle sequence_no must be a positive integer"
                )
            if raw_sequence < 1:
                return self._fail_build(
                    "canonical lifecycle sequence_no must be a positive integer"
                )
            if not run_id or not signal_id or not causal_parent_id:
                return self._fail_build(
                    "canonical lifecycle telemetry requires run_id, signal_id, and causal_parent_id"
                )
            outgoing_envelope = payload["correlation_envelope"]
            if outgoing_envelope["causation_event_id"] != causal_parent_id:
                return self._fail_build(
                    "causal_parent_id must match correlation envelope causation_event_id"
                )
            journey_id = str(outgoing_envelope["journey_id"])
            loop_run_id = str(
                event_metadata.get("loop_run_id") or f"lr-{run_id}"
            )
            payload.update(
                {
                    "aggregate_type": "trade_journey",
                    "aggregate_id": journey_id,
                    "sequence_no": raw_sequence,
                    "causal_parent_id": causal_parent_id,
                    "source_mode": "live",
                    "run_id": run_id,
                    "loop_run_id": loop_run_id,
                    "signal_id": signal_id,
                }
            )
            event_metadata.setdefault("journey_id", journey_id)
            event_metadata.setdefault("loop_run_id", loop_run_id)
            event_metadata.setdefault("source_mode", "live")
            for field in (
                "decision_id",
                "risk_decision_id",
                "client_order_id",
                "order_id",
                "fill_id",
                "position_id",
                "symbol",
            ):
                value = event_metadata.get(field)
                if value not in (None, ""):
                    payload[field] = value
            if event_type == "position_snapshot":
                position_qty = event_metrics.get("position_qty")
                if position_qty is not None:
                    payload["position_qty"] = position_qty
                price = event_metrics.get("price")
                if price is not None:
                    payload["price"] = price
        return payload

    def _resolve_persona_id(
        self,
        binding: Mapping[str, Any],
        event_metadata: Mapping[str, Any],
    ) -> str:
        binding_metadata = (
            binding.get("metadata") if isinstance(binding.get("metadata"), Mapping) else {}
        )
        candidates = (
            self._identity.persona_id,
            binding.get("persona_id"),
            binding.get("sponsor_persona_id"),
            binding_metadata.get("persona_id"),
            binding_metadata.get("sponsor_persona_id"),
            event_metadata.get("persona_id"),
            event_metadata.get("sponsor_persona_id"),
            os.getenv("PANTHEON_PERSONA_ID"),
        )
        for candidate in candidates:
            cleaned = _clean_text(candidate)
            if cleaned:
                return cleaned
        return ""

    def emit(
        self,
        event_type: str,
        metrics: dict[str, Any],
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        if not self._enabled:
            return False

        payload = self.build_event(event_type, metrics, metadata)
        if payload is None:
            return False

        return self.emit_payload(payload)

    def emit_payload(self, payload: Mapping[str, Any]) -> bool:
        """Deliver an already-built immutable event for exact retry.

        Important producer events are staged durably before this method is
        called.  Retrying the stored payload preserves its event ID, metrics,
        metadata, and correlation envelope so telemetry idempotency can safely
        collapse an accepted response that was lost in transit.
        """
        if not self._enabled:
            return False

        try:
            body = json.dumps(dict(payload), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            self._failed += 1
            self._last_error = f"{type(exc).__name__}: {exc}"
            return False
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Tenant-Id": self._tenant_id,
        }
        if self._service_token:
            headers["Authorization"] = f"Bearer {self._service_token}"
        request = urllib.request.Request(
            f"{self._url}/api/telemetry/ingest",
            data=body,
            headers=headers,
            method="POST",
        )
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                status_code = getattr(response, "status", 200)
                if status_code not in {200, 202}:
                    raise RuntimeError(f"telemetry ingest returned HTTP {status_code}")
            self.last_delivery_lag_ms = round((time.monotonic() - t0) * 1000.0, 3)
        except urllib.error.HTTPError as exc:
            self._failed += 1
            self._last_error = f"HTTPError {exc.code}: {exc.reason}"
            return False
        except Exception as exc:  # noqa: BLE001
            self._failed += 1
            self._last_error = f"{type(exc).__name__}: {exc}"
            return False

        self._sent += 1
        self._last_error = None
        return True

    def emit_deploy_started(self) -> bool:
        return self.emit(
            "deploy_started",
            {"action": "deploy_started"},
            metadata={"runtime_package": "paper_execution_runtime"},
        )

    def emit_deploy_completed(self) -> bool:
        return self.emit(
            "deploy_completed",
            {"action": "deploy_completed"},
            metadata={"runtime_package": "paper_execution_runtime"},
        )

    def emit_heartbeat(
        self, metadata: dict[str, Any] | None = None, extra_metrics: dict[str, Any] | None = None
    ) -> bool:
        return self.emit("heartbeat", {"heartbeat": 1, **(extra_metrics or {})}, metadata=metadata)

    def emit_runtime_state_snapshot(self, metadata: dict[str, Any] | None = None) -> bool:
        return self.emit("runtime_state_snapshot", {"state_snapshot": 1}, metadata=metadata)

    def emit_pnl_snapshot(
        self,
        pnl: float,
        metadata: dict[str, Any] | None = None,
        extra_metrics: dict[str, Any] | None = None,
    ) -> bool:
        metrics: dict[str, Any] = {"pnl": float(pnl)}
        if extra_metrics:
            metrics.update(extra_metrics)
        return self.emit("pnl_snapshot", metrics, metadata=metadata)

    def emit_drawdown_snapshot(
        self,
        drawdown_pct: float,
        metadata: dict[str, Any] | None = None,
        extra_metrics: dict[str, Any] | None = None,
    ) -> bool:
        metrics: dict[str, Any] = {"drawdown_pct": float(drawdown_pct)}
        if extra_metrics:
            metrics.update(extra_metrics)
        return self.emit("drawdown_snapshot", metrics, metadata=metadata)

    def _base_metadata(self, binding: dict[str, Any]) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "runtime_role": self._identity.runtime_role,
        }
        binding_effective_at = binding.get("effective_at") or binding.get(
            "binding_effective_at"
        )
        if binding_effective_at not in (None, ""):
            metadata["runtime_binding_effective_at"] = str(binding_effective_at)
        ctx = self._runtime_context
        b_src = {"engine_bridge_repo": ctx.bridge.repo, "engine_bridge_path": ctx.bridge.path, "engine_bridge_commit": ctx.bridge.commit, "runtime_adapter_version": ctx.bridge.runtime_adapter_version, "context_source": ctx.context_source.value} if ctx is not None else binding
        if bridge_meta := _extract_verified_bridge(b_src):
            metadata.update(bridge_meta)
        return metadata

    def _fail_build(self, message: str) -> None:
        self._failed += 1
        self._last_error = message
        return None

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "url": self._url or None,
            "sent": self._sent,
            "failed": self._failed,
            "last_error": self._last_error,
            "delivery_lag_ms": self.last_delivery_lag_ms,
            "event_delivery_lag_ms": self.last_delivery_lag_ms,
        }


class _LifecycleBatch:
    """Ordered canonical lifecycle payloads staged for one atomic admission."""

    def __init__(self, chains: Mapping[str, Mapping[str, Any]]) -> None:
        self.chains: dict[str, dict[str, Any]] = {
            key: dict(value) for key, value in chains.items()
        }
        self.items: list[dict[str, Any]] = []


class LifecycleTelemetryOutboxError(RuntimeError):
    """Raised when canonical lifecycle durability cannot be guaranteed."""


class LifecycleTelemetryOutbox:
    """Crash-safe exact-payload outbox for canonical lifecycle telemetry."""

    _SCHEMA_VERSION = "paper_lifecycle_telemetry_outbox.v1"

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._path = Path(path)
        sweep_stale_temp_siblings(self._path)
        self._lock = threading.RLock()
        self._state = self._empty_state()
        self._load_error: str | None = None
        self._last_error: str | None = None
        self._load()

    @classmethod
    def _empty_state(cls) -> dict[str, Any]:
        return {
            "schema_version": cls._SCHEMA_VERSION,
            "next_admission_no": 1,
            "chains": {},
            "pending": [],
        }

    @staticmethod
    def _strict_copy(value: Any) -> Any:
        return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            candidate = self._strict_copy(raw)
            self._validate_state(candidate)
            self._prune_expired_chains(candidate)
            self._state = candidate
        except (OSError, TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
            self._load_error = f"{type(exc).__name__}: {exc}"
            self._last_error = self._load_error

    @classmethod
    def _validate_state(cls, state: Mapping[str, Any]) -> None:
        if state.get("schema_version") != cls._SCHEMA_VERSION:
            raise ValueError("unsupported lifecycle telemetry outbox schema")
        next_admission_no = state.get("next_admission_no")
        if (
            isinstance(next_admission_no, bool)
            or not isinstance(next_admission_no, int)
            or next_admission_no < 1
        ):
            raise ValueError("lifecycle telemetry next_admission_no must be positive")
        chains = state.get("chains")
        pending = state.get("pending")
        if not isinstance(chains, dict) or not isinstance(pending, list):
            raise ValueError("lifecycle telemetry outbox chains/pending are malformed")
        checkpoint_envelopes: dict[str, dict[str, Any]] = {}
        for journey_id, checkpoint in chains.items():
            if not isinstance(journey_id, str) or not journey_id:
                raise ValueError("lifecycle telemetry chain journey_id is missing")
            if not isinstance(checkpoint, dict):
                raise ValueError("lifecycle telemetry chain checkpoint is malformed")
            sequence_no = checkpoint.get("sequence_no")
            if (
                isinstance(sequence_no, bool)
                or not isinstance(sequence_no, int)
                or sequence_no < 1
            ):
                raise ValueError("lifecycle telemetry chain sequence_no must be positive")
            event_id = str(checkpoint.get("event_id") or "")
            uuid.UUID(event_id)
            envelope = validate_envelope(checkpoint.get("correlation_envelope"))
            if envelope["journey_id"] != journey_id or envelope["event_id"] != event_id:
                raise ValueError("lifecycle telemetry chain envelope does not match checkpoint")
            checkpoint_envelopes[journey_id] = envelope

        seen_admissions: set[int] = set()
        seen_events: set[str] = set()
        last_pending_by_journey: dict[str, dict[str, Any]] = {}
        previous_admission = 0
        for record in pending:
            if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
                raise ValueError("lifecycle telemetry pending record is malformed")
            admission_no = record.get("admission_no")
            if (
                isinstance(admission_no, bool)
                or not isinstance(admission_no, int)
                or admission_no < 1
                or admission_no in seen_admissions
                or admission_no <= previous_admission
            ):
                raise ValueError("lifecycle telemetry admission order is invalid")
            previous_admission = admission_no
            seen_admissions.add(admission_no)
            journey_id = str(record.get("journey_id") or "")
            event_id = str(record.get("event_id") or "")
            sequence_no = record.get("sequence_no")
            payload = record["payload"]
            if journey_id not in chains or event_id in seen_events:
                raise ValueError("lifecycle telemetry pending identity is invalid")
            uuid.UUID(event_id)
            if payload.get("event_id") != event_id:
                raise ValueError("lifecycle telemetry pending payload event_id mismatch")
            if (
                isinstance(sequence_no, bool)
                or not isinstance(sequence_no, int)
                or sequence_no < 1
            ):
                raise ValueError("lifecycle telemetry pending sequence_no must be positive")
            if payload.get("aggregate_type") != "trade_journey":
                raise ValueError("lifecycle telemetry pending aggregate_type mismatch")
            if payload.get("aggregate_id") != journey_id:
                raise ValueError("lifecycle telemetry pending aggregate_id mismatch")
            if payload.get("sequence_no") != sequence_no:
                raise ValueError("lifecycle telemetry pending payload sequence_no mismatch")
            causal_parent_id = str(payload.get("causal_parent_id") or "")
            if not causal_parent_id:
                raise ValueError("lifecycle telemetry pending causal_parent_id is missing")
            payload_envelope = validate_envelope(payload.get("correlation_envelope"))
            if (
                payload_envelope["event_id"] != event_id
                or payload_envelope["journey_id"] != journey_id
                or payload_envelope["causation_event_id"] != causal_parent_id
            ):
                raise ValueError(
                    "lifecycle telemetry pending envelope does not match payload identity"
                )
            prior = last_pending_by_journey.get(journey_id)
            if prior is not None and (
                sequence_no != int(prior["sequence_no"]) + 1
                or causal_parent_id != prior["event_id"]
            ):
                raise ValueError("lifecycle telemetry pending journey chain is not contiguous")
            last_pending_by_journey[journey_id] = {
                "sequence_no": sequence_no,
                "event_id": event_id,
                "correlation_envelope": payload_envelope,
            }
            seen_events.add(event_id)
        if seen_admissions and next_admission_no <= max(seen_admissions):
            raise ValueError("lifecycle telemetry next_admission_no is stale")
        for journey_id, latest in last_pending_by_journey.items():
            checkpoint = chains[journey_id]
            if (
                checkpoint["sequence_no"] != latest["sequence_no"]
                or checkpoint["event_id"] != latest["event_id"]
                or checkpoint_envelopes[journey_id]
                != latest["correlation_envelope"]
            ):
                raise ValueError(
                    "lifecycle telemetry pending payload does not match chain checkpoint"
                )

    @staticmethod
    def _chain_retention_seconds() -> float:
        raw = os.getenv("PANTHEON_LIFECYCLE_CHAIN_RETENTION_SECONDS", "")
        try:
            value = float(raw) if raw.strip() else _LIFECYCLE_CHAIN_RETENTION_DEFAULT_SECONDS
        except ValueError:
            value = _LIFECYCLE_CHAIN_RETENTION_DEFAULT_SECONDS
        return max(value, 0.0)

    @classmethod
    def _prune_expired_chains(
        cls, state: dict[str, Any], *, now: datetime | None = None
    ) -> int:
        """Drop chain checkpoints of journeys with no pending event and no recent event.

        A journey's chain must outlive every path that can still emit an event on
        it: a duplicate/redelivered signal re-enters the same journey while its
        execution decision (30 day TTL in the signal store) exists. A journey is
        therefore released only when nothing of it is pending *and* its last
        event is older than the retention window (default 35 days), so open or
        recently active journeys keep their exact sequence/causal checkpoint.
        """
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(seconds=cls._chain_retention_seconds())
        pending_journeys = {record["journey_id"] for record in state["pending"]}
        expired = []
        for journey_id, checkpoint in state["chains"].items():
            if journey_id in pending_journeys:
                continue
            envelope = checkpoint.get("correlation_envelope") or {}
            stamp = _parse_iso_utc(envelope.get("event_time"))
            if stamp is not None and stamp < cutoff:
                expired.append(journey_id)
        for journey_id in expired:
            del state["chains"][journey_id]
        return len(expired)

    def _require_healthy(self) -> None:
        if self._load_error:
            raise LifecycleTelemetryOutboxError(
                f"lifecycle telemetry outbox load failed: {self._load_error}"
            )

    def _write_state(self, state: Mapping[str, Any]) -> None:
        self._require_healthy()
        try:
            serialized = json.dumps(state, sort_keys=True, allow_nan=False)
            atomic_write_text(self._path, serialized)
            self._last_error = None
        except (OSError, TypeError, ValueError) as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            raise LifecycleTelemetryOutboxError(
                f"lifecycle telemetry outbox persistence failed: {self._last_error}"
            ) from exc

    def verify_writable(self) -> None:
        """Fail before queue consumption when the durable store is unavailable."""
        with self._lock:
            self._write_state(self._state)

    def chains(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            self._require_healthy()
            return self._strict_copy(self._state["chains"])

    def pending(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            self._require_healthy()
            pending = self._state["pending"]
            if limit is not None:
                if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                    raise ValueError("lifecycle telemetry pending limit must be positive")
                pending = pending[:limit]
            return self._strict_copy(pending)

    def admit(
        self,
        *,
        payload: Mapping[str, Any],
        journey_id: str,
        checkpoint: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Atomically persist an exact payload and its advanced chain checkpoint."""
        with self._lock:
            self._require_healthy()
            exact_payload = self._strict_copy(dict(payload))
            exact_checkpoint = self._strict_copy(dict(checkpoint))
            event_id = str(exact_payload.get("event_id") or "")
            sequence_no = exact_checkpoint.get("sequence_no")
            if not journey_id or exact_checkpoint.get("event_id") != event_id:
                raise LifecycleTelemetryOutboxError(
                    "lifecycle telemetry admission identity is invalid"
                )
            uuid.UUID(event_id)
            envelope = validate_envelope(exact_checkpoint.get("correlation_envelope"))
            if envelope["journey_id"] != journey_id or envelope["event_id"] != event_id:
                raise LifecycleTelemetryOutboxError(
                    "lifecycle telemetry admission envelope is invalid"
                )
            for record in self._state["pending"]:
                if record["event_id"] == event_id:
                    if (
                        record["journey_id"] != journey_id
                        or record["sequence_no"] != sequence_no
                        or record["payload"] != exact_payload
                    ):
                        raise LifecycleTelemetryOutboxError(
                            "lifecycle telemetry event_id payload conflict"
                        )
                    return self._strict_copy(record["payload"])
            current = self._state["chains"].get(journey_id)
            expected_sequence = 1 if current is None else int(current["sequence_no"]) + 1
            if sequence_no != expected_sequence:
                raise LifecycleTelemetryOutboxError(
                    "lifecycle telemetry admission sequence is not contiguous"
                )

            candidate = self._strict_copy(self._state)
            admission_no = int(candidate["next_admission_no"])
            candidate["next_admission_no"] = admission_no + 1
            candidate["chains"][journey_id] = exact_checkpoint
            candidate["pending"].append(
                {
                    "admission_no": admission_no,
                    "journey_id": journey_id,
                    "event_id": event_id,
                    "sequence_no": sequence_no,
                    "payload": exact_payload,
                }
            )
            self._prune_expired_chains(candidate)
            self._validate_state(candidate)
            self._write_state(candidate)
            self._state = candidate
            return self._strict_copy(exact_payload)

    def admit_many(
        self,
        items: Iterable[Mapping[str, Any]],
        *,
        batch_id: str,
    ) -> list[dict[str, Any]]:
        """Atomically persist an ordered lifecycle batch in one durable write.

        Each item carries ``payload``, ``journey_id`` and ``checkpoint`` exactly
        as ``admit`` does. Either every payload is admitted or none is, so a
        committed paper fill can never leave a half-written event chain.
        ``batch_id`` is remembered so replaying the same batch after a crash
        between admission and acknowledgement is an idempotent no-op even once
        the payloads were already delivered and removed from ``pending``.
        """
        with self._lock:
            self._require_healthy()
            batch = list(items)
            if not batch or not batch_id:
                raise LifecycleTelemetryOutboxError(
                    "lifecycle telemetry batch admission requires items and a batch id"
                )
            admitted_batches = list(self._state.get("admitted_batches") or [])
            if batch_id in admitted_batches:
                return [
                    self._strict_copy(dict(item["payload"])) for item in batch
                ]
            candidate = self._strict_copy(self._state)
            exact_payloads: list[dict[str, Any]] = []
            for item in batch:
                payload = self._strict_copy(dict(item["payload"]))
                journey_id = str(item["journey_id"])
                checkpoint = self._strict_copy(dict(item["checkpoint"]))
                event_id = str(payload.get("event_id") or "")
                sequence_no = checkpoint.get("sequence_no")
                if not journey_id or checkpoint.get("event_id") != event_id:
                    raise LifecycleTelemetryOutboxError(
                        "lifecycle telemetry admission identity is invalid"
                    )
                uuid.UUID(event_id)
                envelope = validate_envelope(checkpoint.get("correlation_envelope"))
                if envelope["journey_id"] != journey_id or envelope["event_id"] != event_id:
                    raise LifecycleTelemetryOutboxError(
                        "lifecycle telemetry admission envelope is invalid"
                    )
                current = candidate["chains"].get(journey_id)
                expected_sequence = 1 if current is None else int(current["sequence_no"]) + 1
                if sequence_no != expected_sequence:
                    raise LifecycleTelemetryOutboxError(
                        "lifecycle telemetry admission sequence is not contiguous"
                    )
                admission_no = int(candidate["next_admission_no"])
                candidate["next_admission_no"] = admission_no + 1
                candidate["chains"][journey_id] = checkpoint
                candidate["pending"].append(
                    {
                        "admission_no": admission_no,
                        "journey_id": journey_id,
                        "event_id": event_id,
                        "sequence_no": sequence_no,
                        "payload": payload,
                    }
                )
                exact_payloads.append(payload)
            admitted_batches.append(batch_id)
            # Never evicted by count: an id must outlive outbox delivery until the
            # ledger acknowledges the fill (release_batch), otherwise a replay
            # would re-publish the fill with a new sequence_no.
            candidate["admitted_batches"] = admitted_batches
            self._prune_expired_chains(candidate)
            self._validate_state(candidate)
            self._write_state(candidate)
            self._state = candidate
            return [self._strict_copy(payload) for payload in exact_payloads]

    def release_batch(self, batch_id: str) -> None:
        """Forget an admitted batch id once its producer durably acknowledged it."""
        with self._lock:
            self._require_healthy()
            batches = list(self._state.get("admitted_batches") or [])
            if batch_id not in batches:
                return
            candidate = dict(self._state)
            candidate["admitted_batches"] = [b for b in batches if b != batch_id]
            self._validate_state(candidate)
            self._write_state(candidate)
            self._state = candidate

    def acknowledge(self, event_id: str) -> None:
        """Remove a pending record only after a positive remote acknowledgement."""
        self.acknowledge_many((event_id,))

    def acknowledge_many(self, event_ids: Iterable[str]) -> None:
        """Persist one removal for a positively acknowledged delivery batch."""
        with self._lock:
            self._require_healthy()
            acknowledged = {str(event_id) for event_id in event_ids if event_id}
            if not acknowledged:
                return
            remaining = [
                record
                for record in self._state["pending"]
                if record["event_id"] not in acknowledged
            ]
            if len(remaining) == len(self._state["pending"]):
                return
            candidate = self._strict_copy(self._state)
            candidate["pending"] = remaining
            self._prune_expired_chains(candidate)
            self._validate_state(candidate)
            self._write_state(candidate)
            self._state = candidate

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            pending = self._state["pending"]
            return {
                "schema_version": self._SCHEMA_VERSION,
                "path": str(self._path),
                "status": "degraded" if self._last_error else "ok",
                "pending_count": len(pending),
                "chain_count": len(self._state["chains"]),
                "oldest_admission_no": (
                    pending[0]["admission_no"] if pending else None
                ),
                "last_error": self._last_error,
            }


def _member_baseline_refresh_seconds() -> float:
    try:
        return max(1.0, float(os.getenv("PAPER_MEMBER_BASELINE_REFRESH_SECONDS", "300")))
    except ValueError:
        return 300.0


class PaperRuntimeService:
    """Background execution loop plus HTTP-readable runtime state."""

    def __init__(
        self,
        *,
        store: PendingSignalStore | None = None,
        identity: RuntimeIdentity | None = None,
        runtime_manager_client: RuntimeManagerClient | None = None,
        telemetry_emitter: RuntimeTelemetryEmitter | None = None,
        mark_provider: SourceIngestMarkProvider | None = None,
        futures_mark_provider: DatasetFuturesMarkProvider | None = None,
        runtime_context: PantheonRuntimeContext | None = None,
        poll_interval_seconds: float | None = None,
        max_batch_size: int | None = None,
        lifecycle_outbox_path: str | os.PathLike[str] | None = None,
        final_settlement_source: Any = None,
        capital_pool_reader: Callable[[str], Mapping[str, Any] | None] | None = None,
        corporate_action_reader: Callable[..., Mapping[str, Any]] | None = None,
        corporate_action_root: str | os.PathLike[str] | None = None,
    ) -> None:
        self._corporate_action_reader = corporate_action_reader
        self._corporate_action_root = (
            Path(corporate_action_root) if corporate_action_root is not None else None
        )
        if final_settlement_source is None:
            from services.execution.lean_runtime.futures_session_inputs import (
                final_settlement_source_from_env,
            )

            self._final_settlement_source = final_settlement_source_from_env()
        else:
            self._final_settlement_source = final_settlement_source
        if runtime_context is None:
            mf, stg = os.getenv("PANTHEON_RUNTIME_CONTEXT_MANIFEST"), os.getenv("PANTHEON_DEPLOYMENT_STAGE") or os.getenv("PANTHEON_RUNTIME_MODE")
            try:
                runtime_context = PantheonRuntimeContext.from_manifest(mf, expected_stage=stg) if mf and os.path.exists(mf) else PantheonRuntimeContext.from_env(os.environ, expected_stage=stg)
            except RuntimeContextError:
                runtime_context = None
        self._runtime_context = runtime_context
        identity_env = (
            _runtime_context_identity_env(runtime_context, os.environ)
            if runtime_context is not None
            else None
        )
        self._identity = identity or RuntimeIdentity.from_env(identity_env)
        # Resolve queue key: explicit env > binding-scoped > default.
        # The reconciler sets PANTHEON_SIGNAL_QUEUE_KEY for each worker subprocess;
        # direct invocations fall back to PANTHEON_RUNTIME_BINDING_ID if available.
        _explicit_key = os.getenv("PANTHEON_SIGNAL_QUEUE_KEY", "").strip()
        _binding_for_key = (self._identity.binding_id or "").strip()
        if _explicit_key:
            _resolved_queue_key = _explicit_key
        elif _binding_for_key:
            _resolved_queue_key = binding_queue_key(_binding_for_key)
        else:
            _resolved_queue_key = BINDING_QUEUE_KEY_PREFIX
        self._store = store or build_pending_signal_store(
            os.getenv("SIGNAL_STORE_URL", "redis://signal-store:6379"),
            queue_key=_resolved_queue_key,
            default_batch_size=int(os.getenv("PANTHEON_SIGNAL_BATCH_SIZE", "100")),
        )
        self._runtime_manager_client = runtime_manager_client or RuntimeManagerClient(
            base_url=self._identity.runtime_manager_url,
            bearer_token=self._identity.runtime_manager_auth.token,
        )
        self._binding_resolver = RuntimeBindingResolver(
            self._runtime_manager_client,
            self._identity.runtime_id,
            runtime_context=runtime_context,
            runtime_binding_id=self._identity.binding_id,
        )
        self._telemetry = telemetry_emitter or RuntimeTelemetryEmitter(
            self._identity,
            self._binding_resolver,
            runtime_context=runtime_context,
        )
        if _as_bool(os.getenv("PANTHEON_LEGACY_JOURNEY_BFF_PUBLISH_ENABLED")):
            raise RuntimeError(
                "PANTHEON_LEGACY_JOURNEY_BFF_PUBLISH_ENABLED is retired and cannot be enabled. "
                "Direct legacy trade journey publishing to /bff/management/trade-journeys/events "
                "has been removed. Canonical telemetry events via /api/telemetry/events are required."
            )
        self._legacy_journey_publish_enabled = False
        performance_state_path = os.getenv("PANTHEON_PERFORMANCE_STATE_PATH") or None
        lifecycle_scope = "".join(
            character
            if character.isalnum() or character in {"-", "_", "."}
            else "_"
            for character in (
                self._identity.runtime_id
                or self._identity.binding_id
                or "paper-runtime"
            )
        )
        configured_lifecycle_path = (
            str(lifecycle_outbox_path)
            if lifecycle_outbox_path is not None
            else os.getenv("PANTHEON_LIFECYCLE_OUTBOX_PATH")
        )
        if configured_lifecycle_path:
            resolved_lifecycle_path = configured_lifecycle_path
        elif performance_state_path:
            ledger_path = Path(performance_state_path)
            resolved_lifecycle_path = str(
                ledger_path.with_name(f"{ledger_path.name}.lifecycle-outbox.json")
            )
        else:
            resolved_lifecycle_path = str(
                Path("/data/runtime/lifecycle-outbox")
                / f"{lifecycle_scope}.json"
            )
        from services.execution.lean_runtime.member_virtual_book import MemberVirtualBooks

        member_book_path = str(resolved_lifecycle_path) + ".member-books.json"
        member_book_options: dict[str, Any] = {}
        # Deployment replaces runtime IDs and RuntimeBindings when publishing an envelope. Keep
        # immutable member histories under the persona identity across replacements, also when the
        # reconciler sets a per-binding PANTHEON_PERFORMANCE_STATE_PATH (hosted): one book file per
        # persona, never one per binding (MEMBER-BOOK-ADMISSION-GAP-FILL-20261126).
        if (not configured_lifecycle_path or _as_bool(os.getenv('PANTHEON_PAPER_ACCOUNT_LEDGER'))) and self._identity.persona_id:
            import hashlib
            from services.execution.lean_runtime.member_virtual_book import (
                governed_admission_replay_source,
                governed_official_open_source,
            )

            tenant_for_books = os.getenv("PANTHEON_TENANT_ID", "default")
            member_scope = hashlib.sha256(json.dumps([
                tenant_for_books, self._identity.persona_id
            ]).encode()).hexdigest()
            books_dir = Path(resolved_lifecycle_path).parent
            member_book_path = str(books_dir / "member-books" / (member_scope + ".json"))
            # Books written under earlier per-binding files (<binding state>.lifecycle-outbox.json
            # .member-books.json) are read, never moved or deleted, to carry a member's recorded marks once.
            member_book_options["legacy_paths"] = (
                sorted(books_dir.glob("*.member-books.json")) if books_dir.is_dir() else []
            )

            def _registry_entry(artifact_id: str, tenant_id: str) -> Any:
                from services.evolution.approved_baselines import http_registry_entry_reader

                reader = getattr(self, "_member_entry_reader", None) or http_registry_entry_reader
                return reader(artifact_id, tenant_id)

            member_book_options["history_source"] = governed_admission_replay_source(
                entry_reader=_registry_entry,
                tenant_id=(tenant_for_books.strip() or "default"),
            )
            # Null opens of recorded marks are completed from the official daily bar of the same
            # session (tw-official lineage only) on every observe and once at start-up, so rows
            # written before this release are completed on the first pass after deploy
            # (MEMBER-BOOK-OFFICIAL-OPEN-COMPLETION-20261201).
            member_book_options["official_open_source"] = governed_official_open_source()
        if self._corporate_action_reader is not None or self._corporate_action_root is not None:
            from services.execution.lean_runtime.member_virtual_book import (
                governed_corporate_action_source,
            )

            member_book_options["corporate_action_source"] = governed_corporate_action_source(
                root=self._corporate_action_root,
                reader=self._corporate_action_reader,
            )
        elif (not configured_lifecycle_path or _as_bool(os.getenv('PANTHEON_PAPER_ACCOUNT_LEDGER'))) and self._identity.persona_id:
            from services.execution.lean_runtime.member_virtual_book import (
                governed_corporate_action_source,
            )

            member_book_options["corporate_action_source"] = governed_corporate_action_source()
        self._member_virtual_books = MemberVirtualBooks(member_book_path, **member_book_options)
        try:
            self._member_virtual_books.complete_official_opens()
        except Exception as exc:  # noqa: BLE001 - completion never blocks the runtime; retried on observe
            log.warning("member book official open completion deferred: %s", type(exc).__name__)
        self._lifecycle_outbox = LifecycleTelemetryOutbox(resolved_lifecycle_path)
        try:
            self._lifecycle_chains = self._lifecycle_outbox.chains()
            lifecycle_load_error = None
        except LifecycleTelemetryOutboxError as exc:
            self._lifecycle_chains = {}
            lifecycle_load_error = str(exc)
        self._blocked_lifecycle_chains: set[str] = set()
        self._lifecycle_outbox_verified = False
        self._lifecycle_outbox_persistence_error = lifecycle_load_error
        self._lifecycle_delivery_error: str | None = None
        self._fill_publication_error: str | None = None
        self._lifecycle_replay_batch_size = max(
            int(os.getenv("PANTHEON_LIFECYCLE_REPLAY_BATCH_SIZE", "512")),
            1,
        )
        self._mark_provider = mark_provider or SourceIngestMarkProvider()
        # One clock for the futures mark session and the freshness check.
        self._valuation_now: Callable[[], datetime] = lambda: datetime.now(
            timezone.utc
        )
        self._futures_mark_provider = futures_mark_provider or (
            DatasetFuturesMarkProvider(now=lambda: self._valuation_now())
        )
        self._drawdown_tracker = RollingDrawdownTracker(
            window_days=int(os.getenv("PANTHEON_PERFORMANCE_WINDOW_DAYS", "20"))
        )
        self._algo = PaperExecutionAlgorithm(
            event_sink=self._on_order_event,
            deployment_stage=self._identity.deployment_stage or self._identity.runtime_mode or "paper",
            bracket_order_execution_enabled=_as_bool(
                os.getenv("PANTHEON_BRACKET_ORDER_EXECUTION_ENABLED"),
                default=True,
            ),
            state_path=performance_state_path,
            durable_fill_publication=True,
            capital_pool_id=self._identity.capital_pool_id or None,
            binding_resolver=self._binding_resolver,
            capital_pool_reader=capital_pool_reader,
            signal_store=self._store,
        )
        self._algo._after_signal_context_hook = self._maybe_process_futures_lifecycle
        self._algo._session_clock = lambda: self._valuation_now()
        self._last_ca_tick_queried = False
        self._last_ca_tick_symbols: set[str] = set()
        self._account_ledger_enabled = _as_bool(os.getenv("PANTHEON_PAPER_ACCOUNT_LEDGER"))
        self._account_adoption_attempt: tuple[str, bool] | None = None
        self._account_adoption_retry: tuple[str, int, float] | None = None
        self._algo._member_virtual_books = self._member_virtual_books
        self._performance_state_restore_error: str | None = None
        try:
            self._drawdown_tracker.restore(self._algo.performance_window_state())
        except (TypeError, ValueError) as exc:
            self._performance_state_restore_error = f"{type(exc).__name__}: {exc}"
        self._consumer = SignalConsumer(
            store_client=self._store,
            binding_id=self._identity.binding_id or None,
            runtime_id=self._identity.runtime_id or None,
            capital_pool_id=self._identity.capital_pool_id or None,
        )
        self._poll_interval_seconds = poll_interval_seconds or _as_float(
            os.getenv("PANTHEON_RUNTIME_POLL_INTERVAL_SECONDS"),
            1.0,
        )
        self._max_batch_size = max(int(max_batch_size or os.getenv("PANTHEON_SIGNAL_BATCH_SIZE", "100")), 1)
        self._lock = threading.RLock()
        self._shutdown = threading.Event()
        self._thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._started_at = _iso_now()
        self._started_at_dt = datetime.now(timezone.utc)
        self._synthetic_market = (
            SyntheticMarketData()
            if _as_bool(os.getenv("PANTHEON_PAPER_SYNTHETIC_MARKET_DATA"))
            else None
        )
        self._last_poll_at: str | None = None
        self._last_drain_at: str | None = None
        self._last_skipped_status: str | None = None
        self._last_error: str | None = None
        self._last_heartbeat_at: str | None = None
        self._last_state_snapshot_digest: str | None = None
        self._last_state_structural_digest: str | None = None
        self._last_state_snapshot_monotonic: float | None = None
        self._heartbeat_lock = threading.Lock()
        self._last_heartbeat_monotonic: float | None = None
        self._heartbeat_clock = time.monotonic
        self._poll_count = 0
        self._processed_signal_count = 0
        self._execution_event_count = 0
        self._fill_event_count = 0
        self._recent_order_events: list[dict[str, Any]] = []
        self._performance_telemetry: dict[str, Any] = {
            "status": "not_evaluated",
            "code": "performance_not_evaluated",
        }

    def start(self) -> None:
        if self._thread is not None:
            return
        # A durable replay backlog must not delay the HTTP server or heartbeat
        # loop. The normal drain cycle replays a bounded batch before consuming
        # new signals, preserving admission order without blocking startup.
        self._emit_deploy_started()
        self._maybe_emit_heartbeat()

        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="paper-runtime-loop")
        self._thread.start()
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            daemon=True,
            name="paper-runtime-heartbeat",
        )
        self._heartbeat_thread.start()
        self._emit_deploy_completed()

    def stop(self) -> None:
        self._shutdown.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join(timeout=5)

    def _bind_performance_ledger(self, binding: Mapping[str, Any]) -> bool:
        binding_id = str(binding.get('binding_id') or '')
        if not self._account_ledger_enabled:
            return self._algo.BindPerformanceBinding(binding_id)
        if self._account_adoption_attempt is not None and self._account_adoption_attempt[0] == binding_id:
            retry = getattr(self, '_account_adoption_retry', None)
            if (self._account_adoption_attempt[1] or retry is None
                    or retry[0] != binding_id or time.monotonic() < retry[2]):
                return self._account_adoption_attempt[1]
        # Successful adoption and semantic refusals are final per binding.
        # Transient owner reads retry on drain ticks, with no sleeping or writes.
        self._account_adoption_attempt = (binding_id, False)
        transient_read = False
        try:
            identity = paper_account_identity(binding)
            if (identity['runtime_id'] != self._identity.runtime_id
                    or identity['capital_pool_id'] != self._identity.capital_pool_id
                    or identity['tenant_id'] != (os.getenv('PANTHEON_TENANT_ID', 'default').strip() or 'default')):
                raise ValueError('paper_account_runtime_identity_mismatch')
            catalog = self._runtime_manager_client.list_by_pool(identity['capital_pool_id'])
            lineage = verified_paper_account_lineage(binding, catalog)
            path = self._algo._state_path
            if path is None or path.name != paper_account_state_filename(binding):
                raise ValueError('paper_account_state_path_mismatch')
            # Never erase unpublished predecessor fills or an undecodable book.
            # Binding outbox delivery retains its existing owner and retry path.
            for item in lineage:
                legacy_id = item['binding_id']
                slug = (re.sub(r'[^A-Za-z0-9._-]+', '-', legacy_id).strip('._-') or 'binding')[:48]
                legacy_name = f"{slug}-{hashlib.sha256(legacy_id.encode()).hexdigest()[:12]}.json"
                legacy = path.parent / legacy_name
                for candidate, keys in ((legacy, ('pending_fill_publications', 'pending_performance_pair')),
                                        (legacy.with_name(legacy.name + '.lifecycle-outbox.json'), ('pending',))):
                    if candidate.exists():
                        payload = json.loads(candidate.read_text(encoding='utf-8'))
                        if not isinstance(payload, dict) or any(payload.get(key) for key in keys):
                            raise ValueError('paper_account_predecessor_publications_pending')
            url = str(self._identity.telemetry_url or os.getenv('PANTHEON_TELEMETRY_URL', '')).rstrip('/')
            if not url:
                raise ValueError('paper_account_durable_history_unavailable')
            request = urllib.request.Request(
                f"{url}/api/telemetry/paper-accounts/{quote(identity['runtime_id'], safe='')}/history?{urlencode({'binding_id': binding_id})}",
                headers={'Accept': 'application/json', 'X-Tenant-Id': identity['tenant_id'],
                         'Authorization': 'Bearer ' + os.getenv('PANTHEON_TELEMETRY_SERVICE_TOKEN', '').strip()},
                method='GET')
            try:
                response = urllib.request.urlopen(request, timeout=35)
            except urllib.error.HTTPError as exc:
                if exc.code != 503:
                    transient_read = exc.code in (500, 502, 504)
                    raise
                response = exc
            except (TimeoutError, ConnectionError, urllib.error.URLError):
                transient_read = True
                raise
            transient_read = getattr(response, 'code', None) == 503
            with response:
                try:
                    raw = response.read(32 * 1024 * 1024 + 1)
                except (TimeoutError, ConnectionError, urllib.error.URLError, http.client.IncompleteRead):
                    transient_read = True
                    raise
                remaining = getattr(response, 'length', None)
            if len(raw) > 32 * 1024 * 1024:
                transient_read = False
                raise ValueError('paper_account_history_byte_limit')
            # HTTPResponse.read(amt) returns short fixed-length bodies at EOF
            # without raising IncompleteRead. Its remaining length proves the
            # interrupted transport, even if the received prefix is valid JSON.
            if isinstance(remaining, int) and remaining > 0:
                transient_read = True
                raise http.client.IncompleteRead(raw, remaining)
            history = json.loads(raw)
            if history.get('complete') is not True:
                reason = history.get('reason') or 'paper_account_fill_history_incomplete'
                transient_read = reason in {
                    'paper_account_durable_history_read_failed', 'paper_account_durable_history_unavailable',
                    'paper_account_history_deadline', 'paper_account_history_page_timeout',
                } or (transient_read and reason == 'paper_account_fill_history_incomplete')
                raise ValueError(reason)
            transient_read = False
            if (history.get('paper_account') != identity
                    or history.get('binding_lineage') != [item['binding_id'] for item in lineage]):
                raise ValueError('paper_account_history_lineage_mismatch')
            if history.get('unfunded') is True:
                if len(lineage) != 1 or history.get('events') != [] or self._algo._fill_count:
                    raise ValueError('paper_account_unfunded_history_conflict')
                if self._algo._starting_cash_resolved:
                    history['initial_cash'] = self._algo._initial_cash
                else:
                    # A genuinely new, fill-free account uses the existing pool
                    # funding contract, isolated so refusal never writes a book.
                    funding = PaperExecutionAlgorithm(capital_pool_id=identity['capital_pool_id'],
                        capital_pool_reader=self._algo._capital_pool_reader)
                    funding.BindRuntimeBinding(binding)
                    funding._ensure_starting_cash()
                    history['initial_cash'] = funding._initial_cash
            if 'corporate_actions' not in history and history.get('events'):
                ca_rows = self._read_corporate_actions_for_events(history['events'])
                if ca_rows is not None:
                    history['corporate_actions'] = ca_rows
            ok = self._algo.BindPerformanceAccount(binding, catalog, history=history)
            self._account_adoption_attempt = (binding_id, ok)
            self._account_adoption_retry = None
            return ok
        except Exception as exc:
            self._algo._state_binding_error = (str(exc) if isinstance(exc, ValueError)
                                               and str(exc).startswith('paper_account_')
                                               else 'paper_account_history_owner_unavailable')
            if transient_read:
                previous = getattr(self, '_account_adoption_retry', None)
                failures = min(previous[1] + 1, 7) if previous and previous[0] == binding_id else 1
                delay = min(5 * 2 ** (failures - 1), 300)
                self._account_adoption_retry = (binding_id, failures, time.monotonic() + delay)
                log.warning('paper account adoption refused binding=%s reason=%s error_type=%s retry_in_seconds=%s',
                            binding_id, self._algo._state_binding_error, type(exc).__name__, delay)
            else:
                self._account_adoption_retry = None
                log.warning('paper account adoption refused binding=%s reason=%s retryable=false',
                            binding_id, self._algo._state_binding_error)
            return False

    def drain_once(self) -> dict[str, Any]:
        # Lifecycle replay performs remote I/O and a durable JSON rewrite.  It
        # must not hold the service-state lock: readiness/heartbeat readers
        # need to remain responsive while an old outbox is draining.
        with self._lock:
            self._last_poll_at = _iso_now()
        lifecycle_replay_error: BaseException | None = None
        try:
            self._ensure_lifecycle_outbox_ready()
            self._flush_lifecycle_outbox()
        except Exception as exc:  # noqa: BLE001
            lifecycle_replay_error = exc

        with self._lock:
            before = len(self._consumer._processed_signal_ids)
            binding = self._binding_resolver.resolve()
            ledger_binding_failed = False
            try:
                if lifecycle_replay_error is not None:
                    raise lifecycle_replay_error
                if not binding:
                    raise RuntimeError(
                        "RuntimeBinding is required before paper execution can drain signals"
                    )
                self._algo.BindRuntimeBinding(binding)
                binding_id = str(
                    binding.get("binding_id")
                    or binding.get("runtime_binding_id")
                    or ""
                )
                if not self._bind_performance_ledger(binding):
                    ledger = self._algo.performance_ledger()
                    ledger_binding_failed = True
                    self._performance_telemetry = {
                        "status": "invalid_ledger",
                        "code": "performance_ledger_load_failed",
                        "attempted_at": _iso_now(),
                        "state_path": ledger.get("state_path"),
                        "detail": (
                            ledger.get("state_load_error")
                            or ledger.get("state_binding_error")
                            or ledger.get("state_error")
                            or "paper performance ledger binding failed"
                        ),
                    }
                    raise RuntimeError(
                        ledger.get("state_binding_error")
                        or ledger.get("state_error")
                        or "paper performance ledger binding failed"
                    )
                self._replay_pending_fill_publications()
                binding_status = str(binding.get("status") or "").lower()
                if binding_status in _HALT_BINDING_STATUSES:
                    # Safety gate (KILL_SWITCH_AND_SAFE_MODE_EXECUTION_POLICY):
                    # do not execute while the binding is halted; hold signals on
                    # the queue so they replay when the binding returns to active.
                    self._last_skipped_status = binding_status
                    self._last_drain_at = _iso_now()
                    self._last_error = None
                else:
                    self._last_skipped_status = None
                    self._algo._drained_signal_contexts.clear()
                    self._maybe_apply_corporate_actions()
                    fills_before = self._algo._fill_count
                    self._consumer.drain(algo=self._algo)
                    if self._algo._fill_count > fills_before and (
                        not self._last_ca_tick_queried
                        or set(self._algo._held_corporate_action_entitlements())
                        != self._last_ca_tick_symbols
                    ):
                        # A drained fill opened a symbol the pre-drain query did not cover.
                        self._maybe_apply_corporate_actions()
                    self._maybe_process_futures_lifecycle()
                    self._last_drain_at = _iso_now()
                    self._last_error = None
            except Exception as exc:  # noqa: BLE001
                self._last_error = f"{type(exc).__name__}: {exc}"
                log.exception("paper runtime drain failed")
            after = len(self._consumer._processed_signal_ids)
            self._processed_signal_count += max(after - before, 0)
            self._poll_count += 1
            if self._last_error is None:
                if self._synthetic_market is not None:
                    self._synthetic_market.advance(self._algo)
                self._maybe_emit_performance_snapshots()
                self._maybe_emit_heartbeat()
            elif ledger_binding_failed:
                # Execution remains blocked, but surface the durable-ledger
                # failure through the normal heartbeat diagnostics path.
                self._maybe_emit_heartbeat()
            return self.snapshot()

    def _corporate_action_store_available(self) -> bool:
        if getattr(self, "_corporate_action_reader", None) is not None:
            return True
        from services.source_ingestion.corporate_action_reader import _path as _ca_db_path

        root = resolve_corporate_action_store_root(getattr(self, "_corporate_action_root", None))
        return _ca_db_path(root).is_file()

    def _read_corporate_actions_for_events(
        self, events: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]] | None:
        if not self._corporate_action_store_available():
            return None
        symbols: set[str] = set()
        dates: list[date] = []
        for ev in events:
            if not isinstance(ev, Mapping):
                continue
            meta = ev.get("metadata")
            if isinstance(meta, Mapping):
                mapped = taiwan_corporate_action_symbol(meta.get("symbol"))
                if mapped:
                    symbols.add(mapped)
            ev_meta = meta if isinstance(meta, Mapping) else {}
            session = PaperExecutionAlgorithm._fill_trade_session(
                is_market=str(ev_meta.get("order_type") or "market").lower() == "market",
                price_as_of=ev_meta.get("market_price_as_of"),
                filled_at=ev.get("created_at"),
            )
            if session:
                dates.append(date.fromisoformat(session))
        if not symbols:
            return []
        valuation_now = getattr(self, "_valuation_now", None)
        now_dt = valuation_now() if callable(valuation_now) else datetime.now(timezone.utc)
        end_day = (now_dt + timedelta(hours=8)).date()
        start_day = min(dates) if dates else end_day
        if start_day > end_day:
            start_day = end_day
        from services.source_ingestion.corporate_action_reader import (
            CorporateActionUnavailable,
            MAX_SPAN_DAYS,
        )

        if (end_day - start_day).days > MAX_SPAN_DAYS:
            start_day = end_day - timedelta(days=MAX_SPAN_DAYS)
        try:
            res = read_governed_corporate_actions(
                sorted(symbols),
                start_day.isoformat(),
                end_day.isoformat(),
                root=getattr(self, "_corporate_action_root", None),
                as_of=now_dt.isoformat().replace("+00:00", "Z"),
                reader=getattr(self, "_corporate_action_reader", None),
            )
            return list(res.get("actions") or [])
        except CorporateActionUnavailable as exc:
            log.warning("corporate action store unavailable during account recovery: %s", exc)
            return None

    def _maybe_apply_corporate_actions(self) -> list[dict[str, Any]]:
        """Query governed ``tw_corporate_action`` once per tick for eligible held Taiwan symbols only."""
        self._last_ca_tick_queried = False
        self._last_ca_tick_symbols = set()
        entitlements = self._algo._held_corporate_action_entitlements()
        if not entitlements or not self._corporate_action_store_available():
            return []
        valuation_now = getattr(self, "_valuation_now", None)
        now_dt = valuation_now() if callable(valuation_now) else datetime.now(timezone.utc)
        end_day = (now_dt + timedelta(hours=8)).date()
        account_first_session = self._algo._taiwan_session_date(self._algo._first_fill_at)
        eligible_symbols: list[str] = []
        eligible_starts: list[date] = []
        for sym, opened_session in sorted(entitlements.items()):
            basis_session = opened_session or account_first_session
            if basis_session is not None:
                try:
                    sym_start = date.fromisoformat(basis_session) + timedelta(days=1)
                except ValueError:
                    sym_start = end_day - timedelta(days=30)
            else:
                sym_start = end_day - timedelta(days=30)
            if sym_start <= end_day:
                eligible_symbols.append(sym)
                eligible_starts.append(sym_start)
        if not eligible_symbols:
            return []
        start_day = min(eligible_starts)
        from services.source_ingestion.corporate_action_reader import (
            CorporateActionUnavailable,
            MAX_SPAN_DAYS,
        )

        if (end_day - start_day).days > MAX_SPAN_DAYS:
            start_day = end_day - timedelta(days=MAX_SPAN_DAYS)
        if start_day > end_day:
            start_day = end_day
        as_of_iso = now_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        self._last_ca_tick_queried = True
        self._last_ca_tick_symbols = set(entitlements)
        try:
            result = read_governed_corporate_actions(
                eligible_symbols,
                start_day.isoformat(),
                end_day.isoformat(),
                root=getattr(self, "_corporate_action_root", None),
                as_of=as_of_iso,
                reader=getattr(self, "_corporate_action_reader", None),
            )
        except CorporateActionUnavailable as exc:
            log.warning("corporate action reader unavailable for held symbols %s: %s", eligible_symbols, exc)
            return []
        actions = result.get("actions") or []
        if not actions:
            return []
        return self._algo.ApplyCorporateActions(
            actions,
            as_of_session=end_day.isoformat(),
            applied_at=as_of_iso,
            emit_event=True,
        )

    def _maybe_process_futures_lifecycle(self) -> None:
        contexts = list(self._algo._drained_signal_contexts)
        self._algo._drained_signal_contexts.clear()
        if not contexts:
            contexts = [dict(self._algo._current_signal_metadata)]

        for raw_meta in contexts:
            had_open_before = bool(raw_meta.get("_had_open_futures_before_signal"))
            if not had_open_before and not self._algo._has_open_or_pending_stock_futures():
                continue
            meta = {
                k: v
                for k, v in raw_meta.items()
                if k != "_had_open_futures_before_signal"
            }
            session_date = (
                os.getenv("PANTHEON_FUTURES_SESSION_DATE", "").strip()
                or str(
                    meta.get("trade_date")
                    or meta.get("as_of_trading_day")
                    or meta.get("as_of_date")
                    or meta.get("signal_date")
                    or ""
                ).strip()
            )
            if not session_date or self._algo._parse_strict_iso_date(session_date) is None:
                continue

            prev_ctx = self._algo._current_signal_metadata
            self._algo._current_signal_metadata = dict(meta)
            try:
                final_source = (
                    meta.get("final_settlement_source")
                    if meta.get("final_settlement_source") is not None
                    else self._final_settlement_source
                )
                if self._algo._has_open_or_pending_stock_futures():
                    self._algo.SettleExpiringFutures(
                        session_date,
                        final_source,
                        partition_horizon=meta.get("as_of_trading_day"),
                    )

                open_active = self._algo._open_active_stock_future_contracts()
                if not open_active:
                    continue

                has_mark_inputs = (
                    had_open_before
                    or "session_settlement_prices" in meta
                    or "session_settlement_price_reasons" in meta
                    or "futures_mark_unavailable_reason" in meta
                    or "open_futures_contracts" in meta
                )
                if not has_mark_inputs:
                    continue

                raw_prices = meta.get("session_settlement_prices")
                settlement_prices = (
                    dict(raw_prices) if isinstance(raw_prices, Mapping) else {}
                )
                raw_reasons = meta.get("session_settlement_price_reasons")
                reasons_map = (
                    dict(raw_reasons) if isinstance(raw_reasons, Mapping) else {}
                )
                missing_by_contract: dict[str, str] = {}
                validated_prices: dict[str, float] = {}
                for inst_id in open_active:
                    pos = self._algo.get_instrument_position(inst_id) or {}
                    contract = str(pos.get("contract") or "")
                    month = str(pos.get("contract_month") or "")
                    cm_key = f"{contract}:{month}" if contract and month else ""
                    raw_val = (
                        settlement_prices.get(inst_id)
                        if inst_id in settlement_prices
                        else (
                            settlement_prices.get(cm_key)
                            if cm_key and cm_key in settlement_prices
                            else settlement_prices.get(contract)
                        )
                    )
                    price_ok = False
                    if raw_val is not None and not isinstance(raw_val, bool):
                        try:
                            f_val = float(raw_val)
                            if math.isfinite(f_val) and f_val > 0:
                                validated_prices[inst_id] = f_val
                                price_ok = True
                        except (TypeError, ValueError):
                            price_ok = False
                    if not price_ok:
                        reason_val = str(
                            reasons_map.get(inst_id)
                            or meta.get("futures_mark_unavailable_reason")
                            or "settlement_price_missing"
                        ).strip()
                        missing_by_contract[inst_id] = reason_val or "settlement_price_missing"

                if missing_by_contract:
                    summary_reason = (
                        str(meta.get("futures_mark_unavailable_reason") or "").strip()
                        or "; ".join(
                            f"{cid}:{missing_by_contract[cid]}"
                            for cid in sorted(missing_by_contract)
                        )
                    )
                    self._algo._last_futures_mark_diagnostic = {
                        "status": "skipped_missing_settlement_price",
                        "trade_date": session_date,
                        "reason": summary_reason,
                        "missing_contracts": dict(missing_by_contract),
                        "marked_contracts": {},
                    }
                    self._algo._persist_state()
                elif self._algo._last_futures_mark_session_date == session_date:
                    # One mark and one maintenance margin check per session.
                    continue
                else:
                    self._algo.MarkFuturesSession(session_date, validated_prices)
            finally:
                self._algo._current_signal_metadata = prev_ctx

    def process_futures_session(
        self,
        trade_date: Any,
        settlement_prices: Mapping[str, float] | None = None,
        *,
        final_settlement_source: Any = None,
        holidays: Iterable[Any] | None = None,
        check_maintenance: bool = True,
    ) -> dict[str, Any]:
        """Run deterministic futures expiry settlement and session mark-to-market on the runtime ledger."""
        with self._lock:
            binding = self._binding_resolver.resolve()
            if binding:
                self._algo.BindRuntimeBinding(binding)
                binding_id = str(
                    binding.get("binding_id")
                    or binding.get("runtime_binding_id")
                    or ""
                )
                if binding_id and not self._bind_performance_ledger(binding):
                    raise RuntimeError(self._algo.performance_ledger().get('state_binding_error'))
            effective_source = (
                final_settlement_source
                if final_settlement_source is not None
                else self._final_settlement_source
            )
            settled = self._algo.SettleExpiringFutures(
                trade_date,
                effective_source,
                holidays=holidays,
            )
            has_open_futures = any(
                pos.get("kind") == "stock_future"
                and abs(float(pos.get("quantity", 0.0))) > 1e-12
                for pos in self._algo._instrument_positions.values()
            )
            if settlement_prices is not None or has_open_futures:
                reconciliation = self._algo.MarkFuturesSession(
                    trade_date,
                    settlement_prices,
                    holidays=holidays,
                    check_maintenance=check_maintenance,
                )
            else:
                reconciliation = self._algo.ledger_reconciliation_snapshot()
            return {
                "settled_contracts": settled,
                "reconciliation": reconciliation,
                "positions": self._algo.positions(),
            }

    def pool_access_violation(self, requested_pool_id: str | None) -> dict[str, Any] | None:
        requested = str(requested_pool_id or "").strip()
        if not requested:
            return None
        current = self._current_capital_pool_id()
        if current and requested == current:
            return None
        return {
            "status": "blocked",
            "error": "capital_pool_scope_mismatch",
            "requested_capital_pool_id": requested,
            "runtime_capital_pool_id": current,
            "message": "Runtime state, credentials, positions, and PnL are scoped to the active RuntimeBinding capital pool.",
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            lifecycle_outbox = self._lifecycle_outbox.snapshot()
            lifecycle_outbox.update(
                {
                    "persistence_error": self._lifecycle_outbox_persistence_error,
                    "delivery_error": self._lifecycle_delivery_error,
                }
            )
            d_lag = getattr(self._telemetry, "last_delivery_lag_ms", None)
            lags = {"queue_lag_ms": self._current_queue_lag_ms(), "event_delivery_lag_ms": d_lag, "delivery_lag_ms": d_lag}
            return {
                **self._identity.to_health_payload(),
                "status": (
                    "ok"
                    if self._last_error is None
                    and self._lifecycle_outbox_persistence_error is None
                    else "degraded"
                ),
                "runtime_package": "paper_execution_runtime",
                "runtime_package_version": "ep4",
                "paper_execution_ready": True,
                "signal_consumer_ready": True,
                "signal_store": {
                    "kind": getattr(self._store, "kind", type(self._store).__name__),
                    "queue_depth": self._safe_queue_depth(),
                    "batch_size": self._max_batch_size,
                },
                "runtime_context": _runtime_context_snapshot(self._runtime_context),
                "binding_lookup": self._binding_resolver.snapshot(),
                "telemetry": self._telemetry.snapshot(),
                **lags,
                "lifecycle_outbox": lifecycle_outbox,
                "pending_fill_publication_count": len(
                    self._algo.pending_fill_publications()
                ),
                "fill_publication_error": self._fill_publication_error,
                "paper_state": {
                    "started_at": self._started_at,
                    "last_poll_at": self._last_poll_at,
                    "last_drain_at": self._last_drain_at,
                    "last_skipped_status": self._last_skipped_status,
                    "last_heartbeat_at": self._last_heartbeat_at,
                    "poll_count": self._poll_count,
                    "processed_signal_count": self._processed_signal_count,
                    "execution_event_count": self._execution_event_count,
                    **lags,
                    "bracket_order_execution_enabled": bool(
                        getattr(self._algo, "BracketOrderExecutionEnabled", False)
                    ),
                    "bracket_order_execution_stage": getattr(self._algo, "DeploymentStage", "unknown"),
                    "positions": self._algo.positions(),
                    "open_bracket_orders": self._algo.open_bracket_orders(),
                    "recent_order_events": list(self._recent_order_events),
                    "futures_mark_diagnostic": self._algo.futures_mark_diagnostic(),
                    "performance_telemetry": dict(self._performance_telemetry),
                    "member_virtual_books": self._member_book_snapshot(),
                    "last_error": self._last_error,
                },
                "stub_mode": False,
            }

    def _run_loop(self) -> None:
        while not self._shutdown.is_set():
            self.drain_once()
            self._shutdown.wait(self._poll_interval_seconds)

    def _heartbeat_loop(self) -> None:
        interval = max(
            1.0,
            _as_float(os.getenv("PANTHEON_RUNTIME_HEARTBEAT_INTERVAL_SECONDS"), 15.0),
        )
        while not self._shutdown.wait(interval):
            self._maybe_emit_heartbeat()

    @staticmethod
    def _signal_lifecycle_metadata(signal: Mapping[str, Any]) -> dict[str, Any]:
        nested = signal.get("metadata")
        metadata = dict(nested) if isinstance(nested, Mapping) else {}
        for field in (
            "signal_id",
            "strategy_id",
            "run_id",
            "binding_id",
            "runtime_id",
            "source_worker",
            "tenant_id",
            "environment",
            "journey_id",
            "decision_id",
            "correlation_envelope",
            "trade_episode_id",
        ):
            value = signal.get(field)
            if value not in (None, "", [], {}):
                metadata[field] = value
        return metadata

    @staticmethod
    def _canonical_lifecycle_identity(
        metadata: Mapping[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        raw_envelope = metadata.get("correlation_envelope")
        run_id = str(metadata.get("run_id") or "").strip()
        signal_id = str(metadata.get("signal_id") or "").strip()
        if not isinstance(raw_envelope, Mapping) or not run_id or not signal_id:
            return None
        try:
            envelope = validate_envelope(raw_envelope)
        except CorrelationEnvelopeError as exc:
            log.warning("Skipping non-canonical lifecycle telemetry: %s", exc)
            return None
        normalized = dict(metadata)
        normalized["correlation_envelope"] = envelope
        normalized["run_id"] = run_id
        normalized["signal_id"] = signal_id
        normalized["journey_id"] = envelope["journey_id"]
        normalized.setdefault("tenant_id", envelope["tenant_id"])
        normalized.setdefault("environment", envelope["environment"])
        normalized.setdefault("loop_run_id", f"lr-{run_id}")
        return normalized, envelope

    def _record_lifecycle_persistence_failure(
        self,
        exc: BaseException,
        *,
        journey_id: str | None = None,
    ) -> None:
        self._lifecycle_outbox_persistence_error = f"{type(exc).__name__}: {exc}"
        self._lifecycle_outbox_verified = False
        if journey_id:
            self._blocked_lifecycle_chains.add(journey_id)

    def _ensure_lifecycle_outbox_ready(self) -> None:
        if self._lifecycle_outbox_verified:
            return
        try:
            self._lifecycle_outbox.verify_writable()
        except LifecycleTelemetryOutboxError as exc:
            self._record_lifecycle_persistence_failure(exc)
            raise
        self._lifecycle_outbox_verified = True
        self._lifecycle_outbox_persistence_error = None
        self._blocked_lifecycle_chains.clear()

    def _flush_lifecycle_outbox(self) -> bool:
        """Replay one bounded batch in durable admission order."""
        try:
            pending = self._lifecycle_outbox.pending(
                limit=self._lifecycle_replay_batch_size
            )
        except LifecycleTelemetryOutboxError as exc:
            self._record_lifecycle_persistence_failure(exc)
            return False
        if not pending:
            self._lifecycle_delivery_error = None
            return True
        sender = getattr(self._telemetry, "emit_payload", None)
        if not callable(sender):
            self._lifecycle_delivery_error = (
                "canonical lifecycle telemetry emitter lacks exact-payload delivery"
            )
            return False
        acknowledged_event_ids: list[str] = []
        delivery_error: str | None = None
        next_heartbeat_at = time.monotonic() + 10.0
        for record in pending:
            payload = record["payload"]
            try:
                acknowledged = bool(sender(payload))
            except Exception as exc:  # noqa: BLE001
                delivery_error = f"{type(exc).__name__}: {exc}"
                break
            if not acknowledged:
                delivery_error = (
                    f"remote acknowledgement missing for lifecycle event "
                    f"{record['event_id']}"
                )
                break
            acknowledged_event_ids.append(str(record["event_id"]))
            if time.monotonic() >= next_heartbeat_at:
                # A slow remote drain must never make the live runtime appear
                # dead to fleet monitoring.  Heartbeats use the independent
                # telemetry path and do not alter outbox admission order.
                self._maybe_emit_heartbeat()
                next_heartbeat_at = time.monotonic() + 10.0

        if acknowledged_event_ids:
            try:
                self._lifecycle_outbox.acknowledge_many(acknowledged_event_ids)
                self._sync_lifecycle_chains_after_ack()
            except LifecycleTelemetryOutboxError as exc:
                # Exact payloads remain pending on disk. A subsequent replay may
                # duplicate remotely accepted events; ingest idempotency
                # collapses them by event_id.
                self._record_lifecycle_persistence_failure(
                    exc,
                    journey_id=str(pending[0]["journey_id"]),
                )
                return False
        self._lifecycle_delivery_error = delivery_error
        if delivery_error is not None:
            return False
        return self._lifecycle_outbox.snapshot()["pending_count"] == 0

    def _emit_lifecycle_telemetry(
        self,
        event_type: str,
        metrics: dict[str, Any],
        metadata: Mapping[str, Any],
        *,
        event_id: str,
        created_at: str,
        batch: "_LifecycleBatch | None" = None,
    ) -> dict[str, Any] | None:
        canonical = self._canonical_lifecycle_identity(metadata)
        if canonical is None:
            return None
        lifecycle_metadata, incoming_envelope = canonical
        journey_id = str(incoming_envelope["journey_id"])
        chains = self._lifecycle_chains if batch is None else batch.chains
        chain = chains.get(journey_id)
        if chain is None:
            sequence_no = 1
            causal_parent_id = str(incoming_envelope["event_id"])
        else:
            sequence_no = int(chain["sequence_no"]) + 1
            causal_parent_id = str(chain["event_id"])
            previous_envelope = chain.get("correlation_envelope")
            if isinstance(previous_envelope, Mapping):
                lifecycle_metadata["correlation_envelope"] = dict(previous_envelope)

        lifecycle_metadata["sequence_no"] = sequence_no
        lifecycle_metadata["causal_parent_id"] = causal_parent_id
        lifecycle_metadata["source_mode"] = "live"

        builder = getattr(self._telemetry, "build_event", None)
        sender = getattr(self._telemetry, "emit_payload", None)
        if not callable(builder) or not callable(sender):
            exc = LifecycleTelemetryOutboxError(
                "canonical lifecycle telemetry requires exact-payload build/delivery"
            )
            self._record_lifecycle_persistence_failure(exc, journey_id=journey_id)
            raise exc
        payload = builder(
            event_type,
            metrics,
            metadata=lifecycle_metadata,
            event_id=event_id,
            created_at=created_at,
        )
        if payload is None:
            exc = LifecycleTelemetryOutboxError(
                f"canonical lifecycle payload build failed for {event_type}"
            )
            self._record_lifecycle_persistence_failure(exc, journey_id=journey_id)
            raise exc

        outgoing_envelope = payload.get("correlation_envelope")
        if not isinstance(outgoing_envelope, Mapping):
            outgoing_envelope = propagate_envelope(
                lifecycle_metadata["correlation_envelope"],
                producer="execution.paper_runtime",
                event_id=event_id,
                event_time=created_at,
            )
        checkpoint = {
            "sequence_no": sequence_no,
            "event_id": event_id,
            "correlation_envelope": dict(outgoing_envelope),
        }
        if batch is not None:
            # Staged: nothing is durable until the whole batch is admitted.
            batch.chains[journey_id] = checkpoint
            batch.items.append(
                {
                    "payload": payload,
                    "journey_id": journey_id,
                    "checkpoint": checkpoint,
                }
            )
            return payload
        try:
            had_pending = bool(self._lifecycle_outbox.pending())
            exact_payload = self._lifecycle_outbox.admit(
                payload=payload,
                journey_id=journey_id,
                checkpoint=checkpoint,
            )
        except (LifecycleTelemetryOutboxError, CorrelationEnvelopeError) as exc:
            self._record_lifecycle_persistence_failure(exc, journey_id=journey_id)
            if isinstance(exc, LifecycleTelemetryOutboxError):
                raise
            raise LifecycleTelemetryOutboxError(str(exc)) from exc

        # A canonical payload is causally usable after local admission, not
        # after remote acknowledgement. This lets later fill/position payloads
        # join the same durable chain during an ingest outage.
        self._lifecycle_chains[journey_id] = checkpoint
        self._lifecycle_outbox_verified = True
        self._lifecycle_outbox_persistence_error = None
        self._blocked_lifecycle_chains.discard(journey_id)
        if not had_pending:
            self._flush_lifecycle_outbox()
        return exact_payload

    def _on_order_event(self, event: OrderEvent) -> None:
        """Event sink: a committed paper fill or corporate action is never undone by publication."""
        if event.event_type not in {"paper_fill_simulated", CORPORATE_ACTION_ADJUSTED_EVENT_TYPE}:
            self._handle_order_event(event)
            return
        try:
            self._handle_order_event(event)
        except Exception as exc:  # noqa: BLE001
            # The ledger already committed this fill. Raising would DLQ the
            # signal and leave its execution fence in_progress forever, so the
            # financial state would be stranded with no lifecycle record.
            # The staged record in the ledger is replayed by the next drain.
            self._fill_publication_error = f"{type(exc).__name__}: {exc}"
            log.exception(
                "committed paper fill %s lifecycle publication deferred for replay",
                event.event_id,
            )
            return
        self._fill_publication_error = None
        self._ack_fill_publication(event.event_id)

    def _ack_fill_publication(self, event_id: str) -> None:
        if not self._algo.ack_fill_publication(event_id):
            return
        try:
            self._lifecycle_outbox.release_batch(event_id)
        except LifecycleTelemetryOutboxError:
            log.exception("admitted batch %s release deferred", event_id)

    def _replay_pending_fill_publications(self) -> None:
        """Re-publish committed fills whose lifecycle chain was interrupted."""
        for record in self._algo.pending_fill_publications():
            try:
                event = OrderEvent(**record)
                self._handle_order_event(event, replay=True)
            except Exception as exc:  # noqa: BLE001
                self._fill_publication_error = f"{type(exc).__name__}: {exc}"
                log.exception(
                    "pending committed fill %s replay failed", record.get("event_id")
                )
                return
            self._fill_publication_error = None
            self._ack_fill_publication(str(record["event_id"]))

    def _emit_instrument_counterfactuals(
        self, rows: Any, *, created_at: str
    ) -> int:
        """Publish ``persona_instrument_counterfactual`` rows, one event each.

        The event id is derived from ``(decision_id, instrument_id)`` so a
        redelivery collapses at ingest, and the telemetry runtime summary keys
        its fold the same way.  Delivery is best effort and never raises into
        the signal path: a failed row is logged and counted by the emitter.
        """
        if not isinstance(rows, (list, tuple)):
            return 0
        builder = getattr(self._telemetry, "build_event", None)
        sender = getattr(self._telemetry, "emit_payload", None)
        if not callable(builder) or not callable(sender):
            return 0
        delivered = 0
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            decision_id = _clean_text(row.get("decision_id"))
            instrument_id = _clean_text(row.get("instrument_id"))
            if not decision_id or not instrument_id:
                continue
            metadata = {
                "runtime_package": "paper_execution_runtime",
                "sim_fill_flag": False,
                "is_real_order": False,
                "is_real_capital": False,
                "submitted_to_broker": False,
                "capital_scale_pct": 0,
            }
            metadata.update(dict(row))
            # Deterministic event content: a row's time is its grading session, so any carrier
            # emits the identical event (an exact duplicate at ingest, never a conflict).
            session = _clean_text(row.get("graded_session"))
            row_created_at = f"{session}T00:00:00+00:00" if session else created_at
            try:
                payload = builder(
                    "persona_instrument_counterfactual",
                    {"action": "instrument_counterfactual_graded"},
                    metadata=metadata,
                    event_id=str(
                        uuid.uuid5(
                            _LIFECYCLE_UUID_NAMESPACE,
                            f"persona_instrument_counterfactual:{decision_id}:{instrument_id}",
                        )
                    ),
                    created_at=row_created_at,
                )
                if payload is not None and sender(payload):
                    delivered += 1
                else:
                    log.warning(
                        "instrument counterfactual row %s/%s was not delivered",
                        decision_id,
                        instrument_id,
                    )
            except Exception:  # noqa: BLE001 - grading rows never block the signal path
                log.exception(
                    "instrument counterfactual row %s/%s delivery failed",
                    decision_id,
                    instrument_id,
                )
        return delivered

    def _member_book_snapshot(self, **scope) -> list[dict[str, Any]]:
        """Member virtual books with each member's own approved baseline and comparison."""
        from services.evolution.approved_baselines import (
            baseline_key, http_registry_entry_reader, resolve_member_baseline,
        )

        # Registry owner read by default; tests may inject a reader.
        reader = getattr(self, "_member_entry_reader", None) or http_registry_entry_reader
        persona_id = getattr(self._identity, "persona_id", None) or ""
        tenant_id = os.getenv("PANTHEON_TENANT_ID", "default").strip() or "default"

        # Report-only comparison input: one registry read per (artifact, checksum) per refresh
        # interval (success, absence and failure alike), and one log record per failure per interval.
        interval = _member_baseline_refresh_seconds()
        cache = self.__dict__.setdefault("_member_baseline_cache", {})

        def resolve(artifact_id, checksum, symbols):
            key = (tenant_id, artifact_id, checksum)
            now = time.monotonic()
            hit = cache.get(key)
            if hit is None or now - hit[0] >= interval:
                entry, failure = None, None
                try:
                    entry = reader(artifact_id, tenant_id) if callable(reader) else None
                except Exception as exc:  # noqa: BLE001 - an unreadable owner record is a missing baseline
                    failure = "registry_read_unavailable:" + type(exc).__name__
                    log.warning(
                        "member baseline registry read failed for %s (%s); next attempt in %ss",
                        artifact_id, failure, int(interval),
                    )
                hit = cache[key] = (now, entry, failure)
            _, entry, failure = hit
            if failure:
                return {"status": "no_approved_baseline", "reason": failure,
                        "baseline_key": baseline_key(tenant_id, persona_id, artifact_id, checksum)}
            return resolve_member_baseline(
                tenant_id=tenant_id, persona_id=persona_id, artifact_ref=artifact_id,
                checksum=checksum, entry=entry, universe=symbols,
            )

        return self._member_virtual_books.snapshot(baseline_resolver=resolve, **scope)

    def _import_parked_decision(self, parked_event: Any, signal_metadata: Mapping[str, Any]) -> None:
        try:
            if isinstance(parked_event, Mapping):
                # Admit the exact upstream park into the existing outbox before
                # continuing its chain. Ingest collapses the exact duplicate.
                envelope = validate_envelope(parked_event.get("correlation_envelope"))
                journey_id = str(envelope["journey_id"])
                if (
                    parked_event.get("event_type") != "trade_decision"
                    or parked_event.get("sequence_no") != 1
                    or (parked_event.get("metadata") or {}).get("decision_status") != "pending_settlement"
                    or journey_id != signal_metadata.get("journey_id")
                    or parked_event.get("signal_id") != signal_metadata.get("signal_id")
                    or parked_event.get("run_id") != signal_metadata.get("run_id")
                ):
                    raise LifecycleTelemetryOutboxError("invalid upstream park event")
                if journey_id not in self._lifecycle_chains:
                    checkpoint = {"sequence_no": 1, "event_id": parked_event["event_id"],
                                  "correlation_envelope": dict(envelope)}
                    self._lifecycle_outbox.admit(
                        payload=parked_event, journey_id=journey_id, checkpoint=checkpoint,
                    )
                    self._lifecycle_chains[journey_id] = checkpoint
                    self._flush_lifecycle_outbox()
        except (CorrelationEnvelopeError, ValueError, TypeError) as exc:
            raise LifecycleTelemetryOutboxError("invalid upstream park event") from exc

    def _handle_order_event(self, event: OrderEvent, *, replay: bool = False) -> None:
        if event.event_type == "signal_generation":
            signal_metadata = self._signal_lifecycle_metadata(event.metadata)
            parked_event = signal_metadata.pop("parked_decision_event", None)
            member_views = signal_metadata.get("portfolio_member_views")
            # A released daily decision carries its decision bar: the books date it on that session.
            decision_bar = signal_metadata.pop("decision_market_data", None)
            if isinstance(member_views, dict) and member_views:
                mark = decision_bar or signal_metadata.get("market_data") or {}
                self._member_virtual_books.observe(
                    binding_id=signal_metadata["binding_id"],
                    envelope_checksum=signal_metadata["artifact_checksum"],
                    symbol=event.symbol, event_time=mark.get("event_time"),
                    price=mark.get("close") if mark.get("close") is not None else mark.get("price"),
                    source_ref=mark.get("source_ref"), members=member_views,
                    bar_frequency=signal_metadata["portfolio_bar_frequency"],
                    open_price=mark.get("open"),
                )
                signal_metadata["member_virtual_books"] = self._member_book_snapshot(
                    binding_id=signal_metadata["binding_id"],
                    envelope_checksum=signal_metadata["artifact_checksum"],
                )
            signal_metadata.setdefault("symbol", event.symbol)
            signal_metadata.setdefault("order_type", event.metadata.get("order_type", "MARKET"))
            occurred_at = str(event.metadata.get("timestamp") or event.created_at)
            # The view fields belong to signal_generation; the instrument
            # decision record belongs to trade_decision.
            decision_metadata = dict(signal_metadata)
            signal_metadata.pop("expression_decision", None)
            # Counterfactual grading rows for earlier decisions ride on this
            # signal; they are published as their own events, not as lifecycle
            # metadata of this journey.
            counterfactual_rows = decision_metadata.pop(
                "instrument_counterfactual_rows", None
            )
            signal_metadata.pop("instrument_counterfactual_rows", None)
            try:
                self._import_parked_decision(parked_event, signal_metadata)
                signal_payload = self._emit_lifecycle_telemetry(
                    "signal_generation",
                    {
                        "action": "signal_generated",
                        "signal_quantity": event.quantity,
                    },
                    signal_metadata,
                    event_id=event.event_id,
                    created_at=occurred_at,
                )
            except LifecycleTelemetryOutboxError:
                # Pending stores remove on claim. Put the exact signal back when
                # local admission fails so execution cannot continue without a
                # durable lifecycle record.
                enqueue = getattr(self._store, "enqueue", None)
                if callable(enqueue):
                    try:
                        enqueue(dict(event.metadata))
                    except Exception as enqueue_exc:  # noqa: BLE001
                        log.exception(
                            "failed to requeue signal after lifecycle admission failure: %s",
                            enqueue_exc,
                        )
                raise
            if signal_payload is not None:
                decision_event_id = str(
                    uuid.uuid5(
                        _LIFECYCLE_UUID_NAMESPACE,
                        f"{event.event_id}:trade_decision",
                    )
                )
                self._emit_lifecycle_telemetry(
                    "trade_decision",
                    {"action": "trade_decision_recorded"},
                    decision_metadata,
                    event_id=decision_event_id,
                    created_at=occurred_at,
                )
                self._emit_instrument_counterfactuals(
                    counterfactual_rows, created_at=occurred_at
                )
            return

        event_payload = event.to_dict()
        if not replay:
            self._execution_event_count += 1
            if event.event_type == "paper_fill_simulated":
                self._fill_event_count += 1
            self._recent_order_events.append(event_payload)
            self._recent_order_events = self._recent_order_events[-20:]
        telemetry_metadata = {
            "runtime_package": "paper_execution_runtime",
            "symbol": event.symbol,
            "sim_fill_flag": event.event_type == "paper_fill_simulated",
            "is_real_order": False,
            "is_real_capital": False,
            "submitted_to_broker": event.submitted_to_broker,
            "capital_scale_pct": 0,
        }
        if event.broker_submission_status:
            telemetry_metadata["broker_submission_status"] = event.broker_submission_status
        telemetry_metadata.update(event.metadata)
        if event.event_type in {"paper_fill_simulated", "order_rejection"}:
            # Keep the requested amount even for partial fills and rejections.
            # This identity travels with the durable lifecycle/fill outbox;
            # replay must never turn one submitted order into two orders.
            telemetry_metadata.setdefault(
                "order_id", event.metadata.get("broker_order_id") or f"paper-order-{event.event_id}"
            )
            telemetry_metadata.setdefault("order_submitted_at", event.created_at)
        if event.event_type == "bracket_order_logged":
            metrics: dict[str, Any] = {
                "action": (
                    "bracket_submitted_to_broker"
                    if event.submitted_to_broker
                    else "bracket_logged_only"
                ),
                "submitted_to_broker": event.submitted_to_broker,
            }
        elif event.event_type == "order_rejection":
            metrics = {
                "rejected_order_count": 1,
                "fill_quantity": 0.0,
                "action": event.action,
                "submitted_to_broker": event.submitted_to_broker,
            }
            for field in ("requested_quantity", "computed_quantity", "holding_quantity"):
                if field in event.metadata:
                    metrics[field] = event.metadata[field]
            is_pre_broker_risk_rejection = (
                not event.submitted_to_broker
                and (
                    telemetry_metadata.get("risk_status") == "rejected"
                    or telemetry_metadata.get("risk_gate_evaluated") is True
                    or telemetry_metadata.get("reason") == "sell_without_holdings"
                    or telemetry_metadata.get("reject_reason") == "sell_without_holdings"
                    or event.broker_submission_status == "sell_without_holdings"
                )
            )
            if is_pre_broker_risk_rejection:
                risk_scope = (
                    _clean_text(telemetry_metadata.get("signal_id")) or event.event_id
                )
                telemetry_metadata.setdefault(
                    "risk_decision_id",
                    _clean_text(telemetry_metadata.get("decision_id"))
                    or f"paper-risk-{risk_scope}",
                )
                telemetry_metadata.setdefault("risk_status", "rejected")
        elif event.event_type == "paper_order_simulated":
            metrics = {
                "noop_count": 1,
                "fill_quantity": 0.0,
                "action": event.action,
                "submitted_to_broker": event.submitted_to_broker,
            }
            for field in ("requested_quantity", "computed_quantity"):
                if field in event.metadata:
                    metrics[field] = event.metadata[field]
            if not event.submitted_to_broker and (
                telemetry_metadata.get("decision_status") == "no_order"
                or telemetry_metadata.get("order_status") == "not_submitted"
                or bool(telemetry_metadata.get("noop_reason"))
            ):
                telemetry_metadata.setdefault("risk_status", "skipped")
        elif event.event_type == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE:
            metrics = {
                "action": event.action,
                "quantity_before": event.metadata.get("quantity_before"),
                "quantity_after": event.metadata.get("quantity_after"),
                "quantity_factor": event.metadata.get("quantity_factor"),
                "price_factor": event.metadata.get("price_factor"),
                "cash_delta": event.metadata.get("cash_delta"),
                "submitted_to_broker": False,
            }
        else:
            metrics = {
                "fill_quantity": event.quantity,
                "fill_price": event.fill_price,
                "action": event.action,
                "submitted_to_broker": event.submitted_to_broker,
            }
        if event.event_type in {"paper_fill_simulated", "order_rejection"}:
            requested = event.metadata.get("requested_quantity")
            if requested is None:
                requested = event.metadata.get("computed_quantity")
            if requested is None and event.event_type == "paper_fill_simulated":
                requested = abs(event.quantity)
            try:
                if isinstance(requested, bool):
                    raise ValueError("boolean submitted order quantity")
                requested = _finite_float(requested, field="submitted order quantity")
                requested = abs(requested) if requested != 0 else None
            except ValueError:
                requested = None
            metrics["order_quantity"] = requested
        lifecycle_payload = None
        canonical_lifecycle = (
            event.event_type in _CANONICAL_LIFECYCLE_EVENT_TYPES
            and self._canonical_lifecycle_identity(telemetry_metadata) is not None
        )
        committed_fill = (
            event.event_type == "paper_fill_simulated"
            and event.metadata.get("ledger_committed") is True
        )
        # A committed fill's whole canonical chain is staged and admitted in one
        # durable write, so a build/persistence failure cannot strand a partial
        # chain (e.g. risk_evaluation without the fill and position snapshot).
        batch = (
            _LifecycleBatch(self._lifecycle_chains)
            if committed_fill and canonical_lifecycle
            else None
        )
        if committed_fill and canonical_lifecycle:
            risk_event_id = str(
                uuid.uuid5(
                    _LIFECYCLE_UUID_NAMESPACE,
                    f"{event.event_id}:risk_evaluation",
                )
            )
            risk_metadata = dict(telemetry_metadata)
            risk_metadata.pop("reversal", None)
            risk_scope = (
                _clean_text(telemetry_metadata.get("signal_id")) or event.event_id
            )
            algo_gate = getattr(self._algo, "_last_risk_gate_result", None) or {}
            gate_decision_id = (
                _clean_text(event.metadata.get("risk_decision_id"))
                or _clean_text(telemetry_metadata.get("risk_decision_id"))
                or _clean_text(algo_gate.get("decision_id"))
                or f"paper-risk-{risk_scope}"
            )
            gate_risk_status = (
                _clean_text(event.metadata.get("risk_gate_status"))
                or _clean_text(telemetry_metadata.get("risk_status"))
                or _clean_text(algo_gate.get("risk_status"))
                or "succeeded"
            )
            risk_metadata["risk_decision_id"] = gate_decision_id
            risk_metadata["risk_status"] = gate_risk_status
            self._emit_lifecycle_telemetry(
                "risk_evaluation",
                {
                    "action": "paper_risk_accepted",
                    "risk_quantity": abs(event.quantity),
                    "risk_price": event.fill_price,
                    "submitted_to_broker": False,
                },
                risk_metadata,
                event_id=risk_event_id,
                created_at=event.created_at,
                batch=batch,
            )
            order_event_id = str(
                uuid.uuid5(
                    _LIFECYCLE_UUID_NAMESPACE,
                    f"{event.event_id}:order_submitted",
                )
            )
            telemetry_metadata.setdefault("order_id", f"paper-order-{order_event_id}")
            telemetry_metadata.setdefault("fill_id", f"paper-fill-{event.event_id}")
            order_metadata = dict(telemetry_metadata)
            order_metadata.pop("reversal", None)
            self._emit_lifecycle_telemetry(
                "order_submitted",
                {
                    "action": "paper_order_submitted",
                    "order_quantity": metrics["order_quantity"],
                    "order_price": event.fill_price,
                },
                order_metadata,
                event_id=order_event_id,
                created_at=event.created_at,
                batch=batch,
            )
            accepted_event_id = str(
                uuid.uuid5(
                    _LIFECYCLE_UUID_NAMESPACE,
                    f"{event.event_id}:order_accepted",
                )
            )
            accepted_metadata = dict(order_metadata)
            accepted_metadata.setdefault(
                "broker_order_id", f"paper-accepted-{order_event_id}"
            )
            accepted_metadata["broker_submission_status"] = "simulated_accepted"
            self._emit_lifecycle_telemetry(
                "order_accepted",
                {
                    "action": "paper_order_accepted",
                    "order_quantity": abs(event.quantity),
                    "order_price": event.fill_price,
                    "submitted_to_broker": False,
                },
                accepted_metadata,
                event_id=accepted_event_id,
                created_at=event.created_at,
                batch=batch,
            )
        if canonical_lifecycle and (
            event.event_type != "paper_fill_simulated" or committed_fill
        ):
            lifecycle_payload = self._emit_lifecycle_telemetry(
                event.event_type,
                metrics,
                telemetry_metadata,
                event_id=event.event_id,
                created_at=event.created_at,
                batch=batch,
            )
        if lifecycle_payload is None and not canonical_lifecycle:
            builder = getattr(self._telemetry, "build_event", None)
            sender = getattr(self._telemetry, "emit_payload", None)
            if (
                event.event_type == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE
                and callable(builder)
                and callable(sender)
            ):
                built = builder(
                    event.event_type,
                    metrics,
                    metadata=telemetry_metadata,
                    event_id=event.event_id,
                    created_at=event.created_at,
                )
                if built is not None:
                    delivered = sender(built)
                    if (
                        delivered is False
                        and getattr(self._telemetry, "enabled", False)
                        and self._algo._durable_fill_publication
                    ):
                        raise RuntimeError(
                            f"corporate action telemetry delivery deferred for {event.event_id}"
                        )
                elif (
                    getattr(self._telemetry, "enabled", False)
                    and self._algo._durable_fill_publication
                ):
                    raise RuntimeError(
                        f"corporate action telemetry payload build failed for {event.event_id}"
                    )
                else:
                    self._telemetry.emit(event.event_type, metrics, metadata=telemetry_metadata)
            else:
                delivered = self._telemetry.emit(event.event_type, metrics, metadata=telemetry_metadata)
                if (
                    event.event_type == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE
                    and delivered is False
                    and getattr(self._telemetry, "enabled", False)
                    and self._algo._durable_fill_publication
                ):
                    raise RuntimeError(
                        f"corporate action telemetry delivery deferred for {event.event_id}"
                    )

        if (
            committed_fill
            and lifecycle_payload is not None
        ):
            fill_count = int(event.metadata.get("ledger_fill_count") or 0)
            position_event_id = str(
                uuid.uuid5(
                    _LIFECYCLE_UUID_NAMESPACE,
                    f"{event.event_id}:position_snapshot",
                )
            )
            position_metadata = dict(telemetry_metadata)
            position_metadata.pop("reversal", None)
            position_metadata.update(
                {
                    "ledger_committed": True,
                    "ledger_fill_count": fill_count,
                    "source_fill_event_id": event.event_id,
                    "position_id": (
                        f"{self._identity.runtime_id or 'paper-runtime'}:"
                        f"{event.symbol}:{fill_count}"
                    ),
                }
            )
            # Use the values committed with the fill, not live algorithm state,
            # so a replay after restart builds the identical position payload.
            position_quantity = event.metadata.get("position_quantity")
            if position_quantity is None:
                position_quantity = self._algo._holding(event.symbol).Quantity
            position_quantity = float(position_quantity)
            position_price = float(event.fill_price)
            position_cash = event.metadata.get("ledger_cash")
            if position_cash is None:
                position_cash = float(self._algo._cash)
            self._emit_lifecycle_telemetry(
                "position_snapshot",
                {
                    "action": "position_snapshot_committed",
                    "position_qty": position_quantity,
                    "price": position_price,
                    "cash": float(position_cash),
                },
                position_metadata,
                event_id=position_event_id,
                created_at=event.created_at,
                batch=batch,
            )
        if batch is not None and batch.items:
            self._admit_lifecycle_batch(batch, batch_id=event.event_id)

    def _sync_lifecycle_chains_after_ack(self) -> None:
        """Drop cached chains the outbox removed for closed, fully delivered journeys."""
        try:
            durable = self._lifecycle_outbox.chains()
        except LifecycleTelemetryOutboxError:
            return
        for journey_id in [j for j in self._lifecycle_chains if j not in durable]:
            self._lifecycle_chains.pop(journey_id, None)
            self._blocked_lifecycle_chains.discard(journey_id)

    def _admit_lifecycle_batch(self, batch: _LifecycleBatch, *, batch_id: str) -> None:
        journeys = {str(item["journey_id"]) for item in batch.items}
        try:
            had_pending = bool(self._lifecycle_outbox.pending())
            self._lifecycle_outbox.admit_many(batch.items, batch_id=batch_id)
        except (LifecycleTelemetryOutboxError, CorrelationEnvelopeError) as exc:
            for journey_id in journeys:
                self._record_lifecycle_persistence_failure(exc, journey_id=journey_id)
            if isinstance(exc, LifecycleTelemetryOutboxError):
                raise
            raise LifecycleTelemetryOutboxError(str(exc)) from exc
        # The durable chain is authoritative. A replay of an already-admitted
        # batch is a no-op on disk, so adopting the re-staged (further advanced)
        # in-memory chain would desynchronise the next event's sequence_no.
        durable_chains = self._lifecycle_outbox.chains()
        for journey_id in journeys:
            durable = durable_chains.get(journey_id)
            self._lifecycle_chains[journey_id] = (
                durable if durable is not None else batch.chains[journey_id]
            )
            self._blocked_lifecycle_chains.discard(journey_id)
        self._lifecycle_outbox_verified = True
        self._lifecycle_outbox_persistence_error = None
        if not had_pending:
            self._flush_lifecycle_outbox()

    def _maybe_emit_heartbeat(self) -> None:
        if not self._telemetry.enabled:
            return
        # The drain loop and the dedicated heartbeat thread both call this; the
        # gate and the last-emit update must be one atomic step.
        with self._heartbeat_lock:
            self._maybe_emit_heartbeat_locked()

    def _maybe_emit_heartbeat_locked(self) -> None:
        now = _iso_now()
        mono_now = self._heartbeat_clock()
        min_interval = max(
            1.0,
            _as_float(os.getenv("PANTHEON_RUNTIME_HEARTBEAT_INTERVAL_SECONDS"), 15.0),
        )
        last_mono = self._last_heartbeat_monotonic
        if last_mono is not None and (mono_now - last_mono) < min_interval:
            return
        q_lag, d_lag = self._current_queue_lag_ms(), getattr(self._telemetry, "last_delivery_lag_ms", None)
        lags = {k: v for k, v in (("queue_lag_ms", q_lag), ("event_delivery_lag_ms", d_lag), ("delivery_lag_ms", d_lag)) if v is not None}
        hb_meta = {
            "runtime_package": "paper_execution_runtime",
            "queue_depth": self._safe_queue_depth(),
            "is_real_order": False,
            "is_real_capital": False,
            "sim_fill_flag": False,
            "capital_scale_pct": 0,
            "runtime_heartbeat": {"connectivity_status": "connected" if self._last_error is None else "degraded", "broker_status": "not_applicable", **lags},
            **lags,
        }
        try:
            emitted = self._telemetry.emit_heartbeat(metadata=hb_meta, extra_metrics=lags)
        except TypeError:
            emitted = self._telemetry.emit_heartbeat(metadata=hb_meta)
        if emitted:
            self._last_heartbeat_at = now
            self._last_heartbeat_monotonic = mono_now
        self._maybe_emit_runtime_state_snapshot()

    def _maybe_emit_runtime_state_snapshot(self) -> None:
        """Send performance_telemetry/member_virtual_books only on a real change.

        The change digest excludes per-tick volatile fields (timestamps, pair
        ids, sequence numbers). A structural change (fill, position or member
        book change) is sent at the next tick; a mark-to-market-only change is
        rate limited to ``PANTHEON_RUNTIME_STATE_SNAPSHOT_MTM_MAX_PER_HOUR``
        per runtime. The digest is advanced only after a successful emit, so
        a failed emit is retried at the next heartbeat tick.
        """
        try:
            state = {
                "performance_telemetry": dict(self._performance_telemetry),
                "member_virtual_books": self._member_book_snapshot(),
                "account_facts": self._account_facts(),
                "risk_policy_facts": self._performance_risk_policy_facts(),
            }
            digest = _state_change_digest(state)
            if digest == self._last_state_snapshot_digest:
                return
            structural = _state_structural_digest(state)
            mono_now = self._heartbeat_clock()
            if (
                self._last_state_snapshot_digest is not None
                and structural == self._last_state_structural_digest
            ):
                max_per_hour = max(
                    0.1,
                    _as_float(
                        os.getenv("PANTHEON_RUNTIME_STATE_SNAPSHOT_MTM_MAX_PER_HOUR"),
                        STATE_SNAPSHOT_MTM_MAX_PER_HOUR_DEFAULT,
                    ),
                )
                last = self._last_state_snapshot_monotonic
                if last is not None and (mono_now - last) < 3600.0 / max_per_hour:
                    return
            meta = {"runtime_package": "paper_execution_runtime", "state_digest": digest, **state}
            emit = getattr(self._telemetry, "emit_runtime_state_snapshot", None)
            if callable(emit):
                emitted = emit(metadata=meta)
            else:
                emitted = self._telemetry.emit("runtime_state_snapshot", {"state_snapshot": 1}, metadata=meta)
        except Exception:  # noqa: BLE001 - state snapshot must never break the heartbeat path
            log.exception("runtime_state_snapshot emit failed")
            return
        if emitted:
            self._last_state_snapshot_digest = digest
            self._last_state_structural_digest = structural
            self._last_state_snapshot_monotonic = mono_now

    def _resolve_active_risk_policy(self) -> RiskPolicy:
        return self._algo._resolve_active_risk_policy()

    @staticmethod
    def _refusal_code(text: Any, default: str) -> str:
        match = _PAPER_ACCOUNT_CODE_RE.search(text) if isinstance(text, str) else None
        return match.group(1) if match else default

    def _account_facts(self) -> dict[str, Any]:
        """Account facts from the last persisted ledger book; every book value is null when refused.

        ``unavailable_reason`` is a fixed code, never exception text, a path or a class name.
        """
        ledger = self._algo.performance_ledger()
        reason: str | None = None
        for text, default in (
            (ledger.get("state_load_error"), "paper_ledger_load_error"),
            (ledger.get("state_binding_error"), "paper_ledger_binding_error"),
            (ledger.get("state_error"), "paper_ledger_persist_error"),
            (self._performance_state_restore_error, "paper_ledger_restore_error"),
        ):
            if text:
                reason = self._refusal_code(text, default)
                break
        book = None if reason else self._algo.published_ledger_book()
        if reason is None and book is None:
            reason = "paper_ledger_book_unsaved"
        if book is None:
            book = {}
        initial_cash = _finite_number(book.get("initial_cash"))
        cash = _finite_number(book.get("cash"))
        if initial_cash is None or initial_cash <= 0:
            initial_cash = None
            cash = None
        fill_count = book.get("fill_count")
        if isinstance(fill_count, bool) or not isinstance(fill_count, int) or fill_count < 0:
            fill_count = None
        revision = book.get("ledger_revision")
        if isinstance(revision, bool) or not isinstance(revision, int):
            revision = None
        return {
            "initial_cash": initial_cash,
            "cash": cash,
            "fill_count": fill_count,
            "ledger_revision": revision,
            "realized_pnl": _finite_number(book.get("realized_pnl")),
            "total_costs": _finite_number(book.get("total_costs")),
            "positions": book.get("positions"),
            "binding_lineage": book.get("binding_lineage"),
            "turnover_by_session": book.get("turnover_by_session"),
            "unavailable_reason": reason or book.get("unavailable_reason"),
        }

    def _performance_risk_policy_facts(self) -> dict[str, Any]:
        """Bound-policy ids and limits in force at this valuation (measurement only).

        Read-only: a policy that cannot be resolved is reported as unavailable, never
        defaulted, and nothing here can change a gate, a size or an admission.
        """
        try:
            policy = self._resolve_active_risk_policy()
            actions = policy.drawdown_actions if isinstance(policy.drawdown_actions, Mapping) else {}
            return {
                "risk_policy_id": policy.risk_policy_id,
                "risk_policy_version": str(policy.version),
                "risk_policy_digest": risk_policy_digest(policy),
                "gross_limit": policy.gross_limit,
                "max_leverage": policy.max_leverage,
                "drawdown_risk_off": actions.get("risk_off"),
                "drawdown_warn": actions.get("warn"),
            }
        except Exception as exc:  # noqa: BLE001 - measurement must not break valuation
            return {"unavailable_reason": type(exc).__name__}

    def _maybe_emit_performance_snapshots(self) -> None:
        if not self._telemetry.enabled:
            return

        if self._algo.pending_performance_pair() is not None:
            self._flush_pending_performance_pair()
            return

        all_symbols = self._algo.mark_symbols()
        # A stock future has no source-ingest snapshot; its mark is the
        # dataset D-1 daily settlement, the value MarkFuturesSession applies.
        symbols = [s for s in all_symbols if not s.startswith("ssf:")]
        futures_symbols = [s for s in all_symbols if s.startswith("ssf:")]
        provider_diagnostic: dict[str, Any]
        provider_marks: dict[str, MarketMark] = {}
        if symbols:
            provider_marks, provider_diagnostic = self._mark_provider.resolve(symbols)
        else:
            provider_diagnostic = self._mark_provider.snapshot(requested_symbols=[])
        if futures_symbols:
            wanted = set(futures_symbols)
            futures_marks, futures_diagnostic = self._futures_mark_provider.resolve(
                [
                    rec
                    for rec in self._algo.open_stock_future_position_records()
                    if rec["instrument_id"] in wanted
                ]
            )
            provider_marks = {**provider_marks, **futures_marks}
            provider_diagnostic = {
                **provider_diagnostic,
                "futures_settlement": futures_diagnostic,
            }
        if provider_marks:
            self._algo.apply_market_marks(provider_marks)

        ledger = self._algo.performance_ledger()
        if (
            ledger.get("state_load_error")
            or ledger.get("state_binding_error")
            or self._performance_state_restore_error
        ):
            self._performance_telemetry = {
                "status": "invalid_ledger",
                "code": "performance_ledger_load_failed",
                "attempted_at": _iso_now(),
                "state_path": ledger.get("state_path"),
                "detail": (
                    ledger.get("state_load_error")
                    or ledger.get("state_binding_error")
                    or self._performance_state_restore_error
                ),
            }
            return
        if ledger.get("state_error"):
            self._performance_telemetry = {
                "status": "invalid_ledger",
                "code": "performance_ledger_persist_failed",
                "attempted_at": _iso_now(),
                "state_path": ledger.get("state_path"),
                "detail": ledger.get("state_error"),
            }
            return
        valuation = value_portfolio(
            initial_cash=ledger["initial_cash"],
            cash=ledger["cash"],
            positions=ledger["positions"],
            # Use only this resolve cycle.  A prior algorithm/security mark
            # must not survive a source timeout or a newly missing symbol.
            marks=provider_marks,
            fill_count=ledger["fill_count"],
            last_fill_at=ledger["last_fill_at"],
            mark_diagnostic=provider_diagnostic,
            max_mark_age_seconds=_as_float(
                os.getenv("PANTHEON_PERFORMANCE_MARK_MAX_AGE_SECONDS"),
                172800.0,
            ),
            now=self._valuation_now(),
        )
        self._performance_telemetry = {
            "status": valuation.status,
            **valuation.diagnostic,
        }
        if valuation.sample is None:
            return

        sample = valuation.sample
        try:
            # The pool drawdown ladder follows the pool's equity at every valuation, not only at order time.
            self._algo.advance_drawdown_ladder(
                policy=self._resolve_active_risk_policy(), equity=sample.portfolio_value, as_of=sample.as_of,
            )
        except Exception as exc:  # noqa: BLE001 - never breaks valuation; the next order re-steps the ladder
            log.warning("drawdown ladder valuation step skipped: %s", type(exc).__name__)
        tracker_checkpoint = self._drawdown_tracker.export_state()
        try:
            drawdown_metrics = self._drawdown_tracker.observe(
                sample,
                initial_equity_as_of=(
                    ledger.get("first_fill_at") or ledger.get("ledger_started_at")
                ),
            )
            if drawdown_metrics is None:
                drawdown_metrics = (
                    self._drawdown_tracker.observe_unchanged_provenance(sample)
                )
        except ValueError as exc:
            self._drawdown_tracker.restore(tracker_checkpoint)
            self._performance_telemetry.update(
                {
                    "status": "invalid_drawdown_series",
                    "code": "invalid_drawdown_series",
                    "detail": str(exc),
                }
            )
            return
        if drawdown_metrics is None:
            self._performance_telemetry.update(
                {
                    "status": "unchanged",
                    "code": "performance_sample_unchanged",
                    "as_of": sample.as_of,
                }
            )
            return

        mark_refs = [mark.to_dict() for mark in sample.marks]
        metadata = {
            "runtime_package": "paper_execution_runtime",
            "runtime_binding_id": ledger.get("binding_id"),
            "queue_depth": self._safe_queue_depth(),
            "is_real_order": False,
            "is_real_capital": False,
            "capital_scale_pct": 0,
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "valuation_as_of": sample.as_of,
            "mark_refs": mark_refs,
            "risk_policy_facts": self._performance_risk_policy_facts(),
            "position_facts": position_facts_from(
                ledger["positions"], {symbol: mark.price for symbol, mark in provider_marks.items()}
            ),
        }
        if ledger.get("paper_account") is not None:
            metadata["paper_account"] = dict(ledger["paper_account"])
        common_metrics = {
            "portfolio_value": sample.portfolio_value,
            "initial_cash": sample.initial_cash,
            "cash": sample.cash,
            "fill_count": sample.fill_count,
            "valuation_mark_count": len(sample.marks),
            **self._performance_snapshot_metrics(),
        }
        pair_id = str(uuid.uuid4())
        staged_at = _iso_now()
        pnl_metadata = {
            **metadata,
            "performance_pair_id": pair_id,
            "performance_pair_leg": "pnl_snapshot",
        }
        drawdown_metadata = {
            **metadata,
            "performance_pair_id": pair_id,
            "performance_pair_leg": "drawdown_snapshot",
        }
        pnl_payload = self._build_performance_event_payload(
            "pnl_snapshot",
            {
                "pnl": sample.pnl,
                **common_metrics,
                "pnl_as_of": sample.as_of,
                "pnl_period_start_at": ledger.get("ledger_started_at"),
            },
            pnl_metadata,
            event_id=str(uuid.uuid4()),
            created_at=staged_at,
        )
        drawdown_payload = self._build_performance_event_payload(
            "drawdown_snapshot",
            {
                "drawdown_pct": drawdown_metrics["drawdown_pct"],
                **common_metrics,
                **{
                    key: value
                    for key, value in drawdown_metrics.items()
                    if key != "drawdown_pct"
                },
            },
            drawdown_metadata,
            event_id=str(uuid.uuid4()),
            created_at=staged_at,
        )
        if pnl_payload is None or drawdown_payload is None:
            self._drawdown_tracker.restore(tracker_checkpoint)
            self._performance_telemetry.update(
                {
                    "status": "emit_failed",
                    "code": "performance_snapshot_build_failed",
                    "detail": getattr(self._telemetry, "snapshot", lambda: {})().get(
                        "last_error"
                    ),
                }
            )
            return
        pair = {
            "schema_version": "paper_performance_pair.v1",
            "pair_id": pair_id,
            "binding_id": str(ledger.get("binding_id") or ""),
            "valuation_as_of": sample.as_of,
            "staged_at": staged_at,
            "next_window": self._drawdown_tracker.export_state(),
            "events": {
                "pnl_snapshot": {"payload": pnl_payload, "acked": False},
                "drawdown_snapshot": {"payload": drawdown_payload, "acked": False},
            },
        }
        if not self._algo.stage_performance_pair(pair):
            self._drawdown_tracker.restore(tracker_checkpoint)
            self._performance_telemetry.update(
                {
                    "status": "state_persist_failed",
                    "code": "performance_pair_stage_failed",
                    "detail": self._algo.performance_ledger().get("state_error"),
                }
            )
            return
        # The staged next window is not committed until both immutable event
        # legs have been acknowledged. A crash resumes from the pending pair.
        self._drawdown_tracker.restore(tracker_checkpoint)
        self._flush_pending_performance_pair()

    def _build_performance_event_payload(
        self,
        event_type: str,
        metrics: dict[str, Any],
        metadata: dict[str, Any],
        *,
        event_id: str,
        created_at: str,
    ) -> dict[str, Any] | None:
        builder = getattr(self._telemetry, "build_event", None)
        if callable(builder):
            return builder(
                event_type,
                metrics,
                metadata,
                event_id=event_id,
                created_at=created_at,
            )
        return None

    def _emit_staged_performance_payload(self, payload: Mapping[str, Any]) -> bool:
        sender = getattr(self._telemetry, "emit_payload", None)
        if callable(sender):
            return bool(sender(payload))
        return False

    def _flush_pending_performance_pair(self) -> bool:
        pending = self._algo.pending_performance_pair()
        if pending is None:
            return True
        pair_id = str(pending["pair_id"])
        events = pending["events"]
        for event_type in ("pnl_snapshot", "drawdown_snapshot"):
            leg = events[event_type]
            if leg["acked"]:
                continue
            if not self._emit_staged_performance_payload(leg["payload"]):
                self._performance_telemetry = {
                    "status": "emit_failed",
                    "code": "performance_snapshot_emit_failed",
                    "attempted_at": _iso_now(),
                    "pair_id": pair_id,
                    "failed_leg": event_type,
                    "as_of": pending["valuation_as_of"],
                    "pnl_snapshot_sent": bool(events["pnl_snapshot"]["acked"]),
                    "drawdown_snapshot_sent": bool(
                        events["drawdown_snapshot"]["acked"]
                    ),
                }
                return False
            if not self._algo.ack_performance_pair_leg(pair_id, event_type):
                self._performance_telemetry = {
                    "status": "state_persist_failed",
                    "code": "performance_pair_ack_persist_failed",
                    "attempted_at": _iso_now(),
                    "pair_id": pair_id,
                    "failed_leg": event_type,
                    "detail": self._algo.performance_ledger().get("state_error"),
                }
                return False
            # Refresh the durable ack state before deciding whether to send the
            # next leg. This makes a process crash resume at the exact boundary.
            pending = self._algo.pending_performance_pair()
            assert pending is not None
            events = pending["events"]

        next_window = pending["next_window"]
        pnl = float(events["pnl_snapshot"]["payload"]["metrics"]["pnl"])
        drawdown = float(
            events["drawdown_snapshot"]["payload"]["metrics"]["drawdown_pct"]
        )
        if not self._algo.finalize_performance_pair(pair_id):
            self._performance_telemetry = {
                "status": "state_persist_failed",
                "code": "performance_pair_finalize_failed",
                "attempted_at": _iso_now(),
                "pair_id": pair_id,
                "detail": self._algo.performance_ledger().get("state_error"),
            }
            return False
        try:
            self._drawdown_tracker.restore(next_window)
        except ValueError as exc:
            self._performance_state_restore_error = f"{type(exc).__name__}: {exc}"
            self._performance_telemetry = {
                "status": "invalid_drawdown_series",
                "code": "performance_window_restore_failed",
                "attempted_at": _iso_now(),
                "pair_id": pair_id,
                "detail": self._performance_state_restore_error,
            }
            return False
        self._performance_telemetry = {
            "status": "emitted",
            "code": "performance_snapshots_emitted",
            "attempted_at": _iso_now(),
            "pair_id": pair_id,
            "as_of": pending["valuation_as_of"],
            "pnl": pnl,
            "drawdown_pct": drawdown,
            "pnl_snapshot_sent": True,
            "drawdown_snapshot_sent": True,
        }
        return True

    # Backward-compatible private hook retained for narrow callers/tests.  It
    # now enforces the paired, fail-closed performance contract.
    def _maybe_emit_pnl_snapshot(self) -> None:
        self._maybe_emit_performance_snapshots()

    def _performance_snapshot_metrics(self) -> dict[str, Any]:
        processed = int(self._processed_signal_count)
        return {
            "processed_signal_count": processed,
            "execution_event_count": int(self._execution_event_count),
            "fill_event_count": int(self._fill_event_count),
            "open_position_count": len(self._algo.positions()),
            "open_bracket_order_count": len(self._algo.open_bracket_orders()),
            "avg_slippage_bps": 0.0,
        }

    def _emit_deploy_started(self) -> None:
        if self._telemetry.enabled:
            self._telemetry.emit_deploy_started()

    def _emit_deploy_completed(self) -> None:
        if self._telemetry.enabled:
            self._telemetry.emit_deploy_completed()

    def _current_queue_lag_ms(self) -> float | None:
        """0 when idle, else age of the oldest pending signal from max(enqueued_at, runtime start)."""
        depth = self._safe_queue_depth()
        if depth is None:
            return None
        if depth <= 0:
            return 0.0
        try:
            raw_ts = self._store.oldest_pending_enqueued_at()
        except Exception:  # noqa: BLE001
            return None
        enq_dt = _parse_iso_utc(raw_ts) if isinstance(raw_ts, str) else None
        if enq_dt is None:
            return None
        wait_start = max(enq_dt, self._started_at_dt)
        lag = (datetime.now(timezone.utc) - wait_start).total_seconds() * 1000.0
        return round(lag, 3) if lag >= 0 else None

    def _safe_queue_depth(self) -> int | None:
        try:
            return int(self._store.queue_depth())
        except Exception:  # noqa: BLE001
            return None

    def _current_capital_pool_id(self) -> str | None:
        binding_snapshot = self._binding_resolver.snapshot()
        if not binding_snapshot.get("capital_pool_id"):
            try:
                self._binding_resolver.resolve()
                binding_snapshot = self._binding_resolver.snapshot()
            except Exception:  # noqa: BLE001
                pass
        for value in (
            binding_snapshot.get("capital_pool_id"),
            self._identity.capital_pool_id,
            self._runtime_context.capital.capital_pool_id if self._runtime_context else None,
        ):
            text = str(value or "").strip()
            if text:
                return text
        return None


_SERVICE: PaperRuntimeService | None = None


def get_service(
    runtime_context: PantheonRuntimeContext | None = None,
    capital_pool_reader: Callable[[str], Mapping[str, Any] | None] | None = None,
    final_settlement_source: Any = None,
) -> PaperRuntimeService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = PaperRuntimeService(
            runtime_context=runtime_context,
            capital_pool_reader=capital_pool_reader,
            final_settlement_source=final_settlement_source,
        )
    return _SERVICE


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        return

    def _write_json(self, status_code: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _runtime_health_response(self) -> tuple[int, dict[str, Any]]:
        snapshot = get_service().snapshot()
        ready = snapshot.get("status") == "ok"
        parsed_path = urlparse(self.path).path
        body = {
            **snapshot,
            "live": True,
            "ready": ready,
            "health_contract": {
                "healthz": "/healthz",
                "livez": "/livez",
                "readyz": "/readyz",
                "legacy": ["/health", "/__health__"],
            },
        }
        if parsed_path in {"/healthz", "/livez"}:
            return 200, body
        return (200 if ready else 503), body

    def _requested_pool_id(self) -> str | None:
        query = parse_qs(urlparse(self.path).query)
        for key in ("capital_pool_id", "pool_id"):
            values = query.get(key) or []
            if values and str(values[0]).strip():
                return str(values[0]).strip()
        return None

    def _pool_guard(self, service: PaperRuntimeService) -> dict[str, Any] | None:
        return service.pool_access_violation(self._requested_pool_id())

    def do_GET(self) -> None:  # noqa: N802
        parsed_path = urlparse(self.path).path
        if parsed_path in {"/", "/__health__", "/health", "/healthz", "/livez", "/readyz"}:
            status_code, body = self._runtime_health_response()
            self._write_json(status_code, body)
            return
        if parsed_path == "/api/runtime/state":
            service = get_service()
            violation = self._pool_guard(service)
            if violation:
                self._write_json(403, violation)
                return
            self._write_json(200, service.snapshot())
            return
        if parsed_path == "/api/runtime/orders":
            service = get_service()
            violation = self._pool_guard(service)
            if violation:
                self._write_json(403, violation)
                return
            snapshot = service.snapshot()
            self._write_json(200, {"orders": snapshot["paper_state"]["recent_order_events"]})
            return
        self._write_json(404, {"status": "not_found", "path": parsed_path})

    def do_POST(self) -> None:  # noqa: N802
        parsed_path = urlparse(self.path).path
        if parsed_path == "/api/runtime/drain":
            service = get_service()
            violation = self._pool_guard(service)
            if violation:
                self._write_json(403, violation)
                return
            self._write_json(200, service.drain_once())
            return
        self._write_json(404, {"status": "not_found", "path": parsed_path})


def main(
    runtime_context: PantheonRuntimeContext | None = None,
    capital_pool_reader: Callable[[str], Mapping[str, Any] | None] | None = None,
    final_settlement_source: Any = None,
) -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    if capital_pool_reader is None:
        # The reconciler launches this module directly as the worker script, so
        # the order gate's pool-policy reader is resolved here as well as in
        # runtime_bootstrap. ``None`` (unconfigured) keeps the legacy path.
        from services.execution.lean_runtime.expression_inputs import (
            capital_pool_reader_from_env,
        )

        capital_pool_reader = capital_pool_reader_from_env()
    if final_settlement_source is None:
        from services.execution.lean_runtime.futures_session_inputs import (
            final_settlement_source_from_env,
        )

        final_settlement_source = final_settlement_source_from_env()
    service = get_service(
        runtime_context=runtime_context,
        capital_pool_reader=capital_pool_reader,
        final_settlement_source=final_settlement_source,
    )
    service.start()
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8010"))
    server = ThreadingHTTPServer((host, port), _Handler)
    print(
        json.dumps(
            {
                "message": "paper execution runtime ready",
                "role": service.snapshot().get("runtime_role"),
                "runtime_package": "paper_execution_runtime",
                "port": port,
                "stub_mode": False,
            }
        ),
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        service.stop()


if __name__ == "__main__":
    main()
