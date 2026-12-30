"""Domain port for Persona, Capital, Deployment, Runtime, Ranking, and Evolution reads.

This module formalizes two disposition-matrix items from the BFF
architecture-cleanup program into typed, testable domain ports:

- ACG-02-011 (MERGE): "Persona, Capital, Deployment and Runtime methods" --
  route reads (and any command-shaped writes) through domain owners; extract
  pure DTO projectors. This module implements the read side: ``PersonaFleetPort``,
  ``CapitalPoolPort``, ``DeploymentPlanPort``, and ``RuntimePort`` are narrow
  wrappers around existing owner stores/services. They accept constructor-injected
  ``store`` objects or ``records_provider``/``*_reader`` callables -- never their
  own storage, and never a direct import of ``main.py`` or ``read_store.py``
  module globals.

- ACG-02-012 (MIGRATE): "ranking, rebalance, allocation, containment, league and
  Evolution methods" -- separate capital-owned behavior from BFF-owned
  composition and remove mixed storage. ``RankingProjectionPort`` and
  ``EvolutionProjectionPort`` own only pure DTO/projection logic (sorting,
  filtering, derivation) that composes reads supplied by injected readers.
  Neither port owns raw entity storage: every dataset they touch (rankings,
  rebalances, capital allocations, containments, persona league, evolution
  programs, evolution decisions) has exactly one named owner/reader injected
  from outside this module.

This module is intentionally READ-ONLY / projector-only. It performs no
writes and holds no module-level singleton state or file/db access of its
own. If a write-shaped operation is ever needed here, it must accept and
delegate to an injected ``command_api`` callable shaped like
``command_executor.py``'s entry points -- never implement local persistence.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple

from starlette.exceptions import HTTPException

from services.control_plane.bff.command_adapters.base import ActionUnavailableError
from services.control_plane.bff.core.owner_reads import (
    authorization,
    cached_owner_call,
    cockpit_read_reuse,
    note_narrow_port_unavailable,
    request_read_cache,
    selected_tenant,
)
from services.control_plane.bff.ports.lifecycle_telemetry_governance import DomainGovernancePort
from services.control_plane.bff.ports.persona_training import OwnerReadUnconfiguredError


def _utc_now_rfc3339() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _is_unconfigured(exc: Exception) -> bool:
    return any(k in str(exc).lower() for k in ("unconfigured", "not configured"))


def _parse_rfc3339(val: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00"))
    except Exception:
        return None


def _deep_copy(value: Any) -> Any:
    # Only authenticated GET projections opt in to borrowing nested owner data.
    # Keep a private outer row for sorting/enrichment; commands and other callers
    # retain their detached mutable results.
    if cockpit_read_reuse.get():
        if isinstance(value, dict):
            return dict(value)
        if isinstance(value, (list, tuple)):
            return list(value)
        return value
    if isinstance(value, dict):
        return {k: _deep_copy(v) if isinstance(v, (dict, list, tuple)) else v for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_deep_copy(v) if isinstance(v, (dict, list, tuple)) else v for v in value]
    return value


# Operational persona lifecycle states, mirrored from the existing BFF
# persona-fleet compatibility surface. This port owns only the projection of
# this set over persona records supplied by an injected reader/store -- it
# does not own persona storage.
PERSONA_OPERATIONAL_LIFECYCLE_STATES = frozenset({
    "active",
    "deployed",
    "ready",
    "running",
    "paper",
    "paper_running",
    "canary",
    "canary_running",
    "live",
    "live_running",
})


# ---------------------------------------------------------------------------
# Persona mutation boundary
# ---------------------------------------------------------------------------

class PersonaMutationPort(Protocol):
    """Explicit write boundary used by Persona lifecycle command handlers.

    ``ReadSurfacePorts`` deliberately exposes none of these methods.  The
    concrete adapter must be backed by the authoritative Persona owner, rather
    than by a BFF projection or an in-process read store.
    """

    def create_persona(
        self,
        *,
        persona_id: str,
        name: str,
        actor_id: str,
        **kwargs: Any,
    ) -> Dict[str, Any]: ...

    def update_persona(
        self,
        persona_id: str,
        *,
        lifecycle_state: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> Optional[Dict[str, Any]]: ...


def _cached_port_records_with_error(
    key: str,
    port: Any,
    store: Any,
    attr: str,
    provider: Optional[Callable[[], List[Dict[str, Any]]]],
) -> Tuple[str, List[Dict[str, Any]], Optional[Exception]]:
    def _load() -> Tuple[str, List[Dict[str, Any]], Optional[Exception]]:
        if store is not None and callable(getattr(store, attr, None)):
            try:
                return "store", list(getattr(store, attr)() or []), None
            except Exception as exc:
                return ("missing", [], None) if _is_unconfigured(exc) else ("unavailable", [], exc)
        if provider is not None:
            try:
                return "service", [dict(r) for r in (provider() or [])], None
            except Exception as exc:
                return ("missing", [], None) if _is_unconfigured(exc) else ("unavailable", [], exc)
        return "missing", [], None
    source, records, err = cached_owner_call((key, id(port), selected_tenant.get()), _load)
    if source == "unavailable":
        note_narrow_port_unavailable(key, err)
    return source, records, err


def _cached_port_records(
    key: str,
    port: Any,
    store: Any,
    attr: str,
    provider: Optional[Callable[[], List[Dict[str, Any]]]],
) -> Tuple[str, List[Dict[str, Any]]]:
    try:
        source, records, _err = _cached_port_records_with_error(key, port, store, attr, provider)
        return source, records
    except Exception as exc:
        if _is_unconfigured(exc):
            return "missing", []
        note_narrow_port_unavailable(key, exc)
        return "unavailable", []


# ---------------------------------------------------------------------------
# Persona Fleet Port (ACG-02-011)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PersonaListRead:
    """A persona list together with the state of the source it was read from.

    ``personas`` is empty when the source is not available, so check
    ``available`` before reading an empty list as "there are no personas".
    """

    source: str  # "store", "service", "missing" or "unavailable"
    personas: List[Dict[str, Any]]
    error: Optional[Exception] = None

    @property
    def available(self) -> bool:
        return self.source not in ("missing", "unavailable")


class PersonaFleetPort:
    """Narrow read port over the Persona registry's fleet/intent surface.

    Wraps an injected ``store`` (following the same duck-typed contract as
    ``read_store.ReadSurfaceStore``: ``list_personas(...)`` / ``get_persona(id)``)
    or a plain ``records_provider`` callable. Never invents its own storage.
    """

    def __init__(
        self,
        *,
        store: Optional[Any] = None,
        records_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    ) -> None:
        self._store = store
        self._records_provider = records_provider

    def _get_raw_records_with_error(self) -> Tuple[str, List[Dict[str, Any]], Optional[Exception]]:
        try:
            return _cached_port_records_with_error(
                "pcr_personas", self, self._store, "list_personas", self._records_provider
            )
        except Exception as exc:
            # cached_owner_call raises when the request's read budget runs out.
            if _is_unconfigured(exc):
                return "missing", [], None
            note_narrow_port_unavailable("pcr_personas", exc)
            return "unavailable", [], exc

    def _get_raw_records(self) -> Tuple[str, List[Dict[str, Any]]]:
        source, records, _error = self._get_raw_records_with_error()
        return source, records

    def get_surface_status(self) -> Dict[str, Any]:
        source, records = self._get_raw_records()
        if source in ("missing", "unavailable"):
            return {
                "status": "unavailable",
                "source": source,
                "message": "Persona registry store is unavailable or unconfigured.",
            }
        return {
            "status": "ok",
            "source": source,
            "message": None,
        }

    @staticmethod
    def _persona_id(record: Mapping[str, Any]) -> str:
        return str(record.get("persona_id") or record.get("id") or "").strip()

    def list_personas(
        self,
        *,
        lifecycle_state: Optional[str] = None,
        mandate: Optional[str] = None,
        strategy_family: Optional[str] = None,
        operational_only: bool = False,
        include_market_persona_defaults: bool = False,
    ) -> List[Dict[str, Any]]:
        """List personas with optional filtering.

        A failed or unwired source reads as an empty list here. A caller that
        must tell that apart from an empty directory uses ``read_personas``.

        ``include_market_persona_defaults`` is accepted for compatibility with
        composite caller interfaces that layer market defaults separately.
        """
        return self.read_personas(
            lifecycle_state=lifecycle_state,
            mandate=mandate,
            strategy_family=strategy_family,
            operational_only=operational_only,
            include_market_persona_defaults=include_market_persona_defaults,
        ).personas

    def read_personas(
        self,
        *,
        lifecycle_state: Optional[str] = None,
        mandate: Optional[str] = None,
        strategy_family: Optional[str] = None,
        operational_only: bool = False,
        include_market_persona_defaults: bool = False,
    ) -> PersonaListRead:
        """``list_personas`` plus the source state of the same read.

        Unlike calling ``get_surface_status`` next to ``list_personas``, the
        state and the rows come from one owner read, with or without a
        request cache.
        """
        source, raw_records, error = self._get_raw_records_with_error()
        copy_fn = (
            dict
            if getattr(getattr(self._store, "__class__", None), "__name__", "")
            == "PersonaRegistryHttpWritePort"
            else _deep_copy
        )
        items: List[Dict[str, Any]] = []
        for record in raw_records:
            if not self._persona_id(record):
                continue
            if lifecycle_state and str(record.get("lifecycle_state") or "") != lifecycle_state:
                continue
            if mandate and str(record.get("mandate") or "") != mandate:
                continue
            if strategy_family and str(record.get("strategy_family") or "") != strategy_family:
                continue
            if (
                operational_only
                and str(record.get("lifecycle_state") or "").strip().lower()
                not in PERSONA_OPERATIONAL_LIFECYCLE_STATES
            ):
                continue
            items.append(copy_fn(record))
        return PersonaListRead(source=source, personas=items, error=error)

    def get_persona(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_id = str(persona_id or "").strip()
        if not clean_id:
            return None
        cache = request_read_cache.get()
        if cache is not None and ("pcr_personas", id(self), selected_tenant.get()) in cache:
            for record in self._get_raw_records()[1]:
                if self._persona_id(record) == clean_id:
                    return _deep_copy(record)
            return None
        if self._store is not None and hasattr(self._store, "get_persona"):
            try:
                found = cached_owner_call(
                    ("pcr_get_persona", id(self), clean_id, selected_tenant.get()),
                    lambda: self._store.get_persona(clean_id),
                )
                return _deep_copy(found) if found is not None else None
            except Exception:
                pass
        for record in self._get_raw_records()[1]:
            if self._persona_id(record) == clean_id:
                return _deep_copy(record)
        return None

    def list_operational_personas(self) -> List[Dict[str, Any]]:
        return self.list_personas(operational_only=True)


# ---------------------------------------------------------------------------
# Capital Pool Port (ACG-02-011)
# ---------------------------------------------------------------------------

class CapitalPoolPort:
    """Narrow read port over the Capital service's pool and binding surface."""

    def __init__(
        self,
        *,
        store: Optional[Any] = None,
        pools_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        bindings_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    ) -> None:
        self._store = store
        self._pools_provider = pools_provider
        self._bindings_provider = bindings_provider

    def _get_raw_pools(self) -> Tuple[str, List[Dict[str, Any]]]:
        return _cached_port_records("pcr_pools", self, self._store, "list_capital_pools", self._pools_provider)

    def _get_raw_bindings(self) -> Tuple[str, List[Dict[str, Any]]]:
        return _cached_port_records("pcr_bindings", self, self._store, "list_bindings", self._bindings_provider)

    def get_surface_status(self) -> Dict[str, Any]:
        pool_source, pools = self._get_raw_pools()
        binding_source, bindings = self._get_raw_bindings()
        if "unavailable" in (pool_source, binding_source) or (pool_source == "missing" and binding_source == "missing"):
            status = "unavailable"
        elif "missing" in (pool_source, binding_source):
            status = "degraded"
        else:
            status = "ok"
        message = "Capital pool store is unavailable or unconfigured." if pool_source in ("missing", "unavailable") else None
        return {
            "status": status,
            "source": pool_source,
            "bindings_source": binding_source,
            "message": message,
        }

    @staticmethod
    def _pool_id(record: Mapping[str, Any]) -> str:
        return str(record.get("pool_id") or record.get("id") or "").strip()

    @staticmethod
    def _binding_id(record: Mapping[str, Any]) -> str:
        return str(record.get("binding_id") or record.get("id") or "").strip()

    def list_capital_pools(
        self,
        *,
        status: Optional[str] = None,
        risk_policy_ref: Optional[str] = None,
        include_market_persona_defaults: bool = False,
    ) -> List[Dict[str, Any]]:
        """List capital pools with optional status and risk_policy_ref filtering.

        ``include_market_persona_defaults`` is accepted for compatibility with
        composite caller interfaces that layer market defaults separately.
        """
        _, raw = self._get_raw_pools()
        items = [_deep_copy(p) for p in raw if self._pool_id(p)]
        if status:
            items = [p for p in items if str(p.get("status") or "") == status]
        expected_policy = str(risk_policy_ref or "").strip()
        if expected_policy:
            items = [
                p
                for p in items
                if str(p.get("risk_policy_ref") or p.get("risk_policy_id") or "").strip() == expected_policy
            ]
        return items

    def get_capital_pool(self, pool_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_id = str(pool_id or "").strip()
        if not clean_id:
            return None
        for pool in self._get_raw_pools()[1]:
            if self._pool_id(pool) == clean_id:
                return _deep_copy(pool)
        return None

    def list_bindings(
        self,
        *,
        persona_id: Optional[str] = None,
        capital_pool_id: Optional[str] = None,
        role: Optional[str] = None,
        validity: Optional[str] = None,
        include_market_persona_defaults: bool = False,
    ) -> List[Dict[str, Any]]:
        """List persona-capital bindings with optional filtering.

        ``include_market_persona_defaults`` is accepted for compatibility with
        composite caller interfaces that layer market defaults separately.
        """
        _, raw = self._get_raw_bindings()
        items = [_deep_copy(b) for b in raw if self._binding_id(b)]
        if persona_id:
            items = [b for b in items if str(b.get("persona_id") or "") == persona_id]
        if capital_pool_id:
            items = [b for b in items if str(b.get("capital_pool_id") or "") == capital_pool_id]
        if role:
            items = [b for b in items if str(b.get("role") or "") == role]
        if validity:
            items = [b for b in items if str(b.get("validity") or "") == validity]
        return items

    def get_binding(self, binding_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_id = str(binding_id or "").strip()
        if not clean_id:
            return None
        for binding in self.list_bindings():
            if self._binding_id(binding) == clean_id:
                return binding
        return None

    def get_bindings_for_pool(self, pool_id: Optional[str]) -> List[Dict[str, Any]]:
        if not pool_id:
            return []
        return self.list_bindings(capital_pool_id=str(pool_id))

    def get_bindings_for_persona(self, persona_id: Optional[str]) -> List[Dict[str, Any]]:
        if not persona_id:
            return []
        return self.list_bindings(persona_id=str(persona_id))

    def read_bindings_for_persona(self, persona_id: Optional[str]) -> List[Dict[str, Any]]:
        """Bindings of one persona, raising when the owner read failed.

        ``get_bindings_for_persona`` reads an owner failure as an empty list.
        This read raises the owner's error instead, so a caller can tell a
        persona that has no binding from a binding read that failed. A binding
        source that is not wired raises ``OwnerReadUnconfiguredError``.
        """
        if not persona_id:
            return []
        source, raw, error = _cached_port_records_with_error(
            "pcr_bindings", self, self._store, "list_bindings", self._bindings_provider
        )
        if source == "unavailable":
            raise error or RuntimeError("persona-capital binding read is unavailable")
        if source == "missing":
            raise OwnerReadUnconfiguredError("persona-capital binding store is unconfigured")
        return [
            _deep_copy(binding)
            for binding in raw
            if self._binding_id(binding) and str(binding.get("persona_id") or "") == str(persona_id)
        ]


# ---------------------------------------------------------------------------
# Deployment Plan Port (ACG-02-011)
# ---------------------------------------------------------------------------

class DeploymentPlanPort:
    """Narrow read port over the Deployment service's plan surface."""

    def __init__(
        self,
        *,
        store: Optional[Any] = None,
        plans_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    ) -> None:
        self._store = store
        self._plans_provider = plans_provider

    def _get_raw_plans_with_error(self) -> Tuple[str, List[Dict[str, Any]], Optional[Exception]]:
        return _cached_port_records_with_error("pcr_plans", self, self._store, "list_deployment_plans", self._plans_provider)

    def _get_raw_plans(self) -> Tuple[str, List[Dict[str, Any]]]:
        return _cached_port_records("pcr_plans", self, self._store, "list_deployment_plans", self._plans_provider)

    def get_surface_status(self) -> Dict[str, Any]:
        source, records = self._get_raw_plans()
        if source in ("missing", "unavailable"):
            return {
                "status": "unavailable",
                "source": source,
                "message": "Deployment plan store is unavailable or unconfigured.",
            }
        return {
            "status": "ok",
            "source": source,
            "message": None,
        }

    @staticmethod
    def _plan_id(record: Mapping[str, Any]) -> str:
        return str(record.get("plan_id") or record.get("id") or "").strip()

    def list_deployment_plans(
        self,
        *,
        status: Optional[str] = None,
        capital_pool_id: Optional[str] = None,
        raise_on_error: bool = False,
    ) -> List[Dict[str, Any]]:
        if raise_on_error:
            _, raw, err = self._get_raw_plans_with_error()
            if err is not None:
                raise err
        else:
            _, raw = self._get_raw_plans()
        items = [_deep_copy(p) for p in raw if self._plan_id(p)]
        if status:
            items = [p for p in items if str(p.get("status") or "").lower() == status.lower()]
        if capital_pool_id:
            items = [
                p
                for p in items
                if str(p.get("capital_pool_id") or p.get("target_pool_id") or "") == capital_pool_id
            ]
        return items

    def get_deployment_plan(self, plan_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_id = str(plan_id or "").strip()
        if not clean_id:
            return None
        for plan in self.list_deployment_plans():
            if self._plan_id(plan) == clean_id:
                return plan
        return None


# ---------------------------------------------------------------------------
# Runtime Port (ACG-02-011)
# ---------------------------------------------------------------------------

TERMINAL_RUNTIME_BINDING_STATUSES = frozenset({"retired", "failed", "failed_inactive"})
_TERMINAL_RUNTIME_BINDING_TIMESTAMPS = ("retired_at", "ended_at", "terminated_at", "deleted_at")


def is_terminal_runtime_binding(record: Mapping[str, Any]) -> bool:
    """Return True when a RuntimeBinding has reached a terminal lifecycle state.

    Non-terminal operational states (``active``, ``paused``, ``pending_pause``,
    ``draining``, ``running``, ``idle``, ``stopped``, or absent status) are
    intentionally treated as non-terminal so callers never drop newly created
    or paused current bindings.
    """
    status = str(record.get("status") or record.get("state") or "").strip().lower()
    if status in TERMINAL_RUNTIME_BINDING_STATUSES:
        return True
    for field in _TERMINAL_RUNTIME_BINDING_TIMESTAMPS:
        value = record.get(field)
        if value not in (None, "") and str(value).strip():
            return True
    return False


def runtime_binding_tenant_id(record: Mapping[str, Any]) -> str:
    """Extract owning tenant_id from a RuntimeBinding (metadata first)."""
    metadata = record.get("metadata")
    meta = metadata if isinstance(metadata, Mapping) else {}
    for source in (meta, record):
        for key in ("tenant_id", "tenantId"):
            value = source.get(key)
            if value not in (None, ""):
                cleaned = str(value).strip()
                if cleaned:
                    return cleaned
    return ""


def runtime_binding_matches_tenant(
    record: Mapping[str, Any],
    *,
    tenant_id: Optional[str] = None,
    allowed_tenants: Optional[Sequence[str]] = None,
) -> bool:
    """Check whether a RuntimeBinding is visible to the resolved tenant scope.

    When neither ``tenant_id`` nor ``allowed_tenants`` is specified, returns
    True (unscoped internal/legacy callers). When both are provided, both
    constraints must hold (intersection). Literal wildcard ``*`` is never
    accepted as a concrete ``tenant_id``. When a scope is active, a binding
    without a matching tenant_id is hidden (fail-closed) unless wildcard ``*``
    is explicitly allowed and no concrete ``tenant_id`` excludes it.
    """
    clean_tenant = str(tenant_id or "").strip()
    if not clean_tenant and allowed_tenants is None:
        return True
    rec_tenant = runtime_binding_tenant_id(record)
    if allowed_tenants is not None:
        allowed = [str(t).strip() for t in allowed_tenants if str(t).strip()]
        if not allowed:
            return False
        if "*" not in allowed and (not rec_tenant or rec_tenant not in allowed):
            return False
    if clean_tenant:
        if clean_tenant == "*":
            return False
        if not rec_tenant or rec_tenant != clean_tenant:
            return False
    return True


def resolve_runtime_read_tenant_scope(
    *,
    tenant_id: Optional[str] = None,
    allowed_tenants: Optional[Sequence[str]] = None,
) -> Tuple[bool, Optional[str], Optional[str], bool]:
    """Validate requested/context tenant scope and pick a concrete owner-read tenant.

    Returns ``(is_valid, effective_tenant, owner_tenant, scope_active)`` where:
    - ``is_valid`` is ``False`` for empty ``allowed_tenants``, disjoint
      ``tenant_id``/``allowed_tenants``, or literal wildcard ``"*"`` as a
      concrete tenant.
    - ``effective_tenant`` is the explicit ``tenant_id`` (or ``selected_tenant``
      when ``allowed_tenants`` is ``None``).
    - ``owner_tenant`` is the single authorized concrete tenant to sync into
      ``owner_reads.selected_tenant`` before the first owner read (if any).
    - ``scope_active`` indicates whether tenant filtering is active.
    """
    clean_tenant = str(tenant_id or "").strip() or None
    ctx_tenant = str(selected_tenant.get() or "").strip() or None
    effective_tenant = clean_tenant or (None if allowed_tenants is not None else ctx_tenant)
    scope_active = bool(effective_tenant) or (allowed_tenants is not None)

    if allowed_tenants is not None:
        normalized_allowed = [str(t).strip() for t in allowed_tenants if str(t).strip()]
        if not normalized_allowed:
            return False, effective_tenant, None, scope_active
        has_wildcard = "*" in normalized_allowed
        if effective_tenant:
            if effective_tenant == "*" or (not has_wildcard and effective_tenant not in normalized_allowed):
                return False, effective_tenant, None, scope_active
            return True, effective_tenant, effective_tenant, scope_active
        concrete_allowed = tuple(dict.fromkeys(t for t in normalized_allowed if t != "*"))
        if not has_wildcard and len(concrete_allowed) == 1:
            return True, effective_tenant, concrete_allowed[0], scope_active
        if ctx_tenant and ctx_tenant != "*" and (has_wildcard or ctx_tenant in concrete_allowed):
            return True, effective_tenant, ctx_tenant, scope_active
        return True, effective_tenant, None, scope_active

    if effective_tenant == "*":
        return False, effective_tenant, None, scope_active
    return True, effective_tenant, effective_tenant, scope_active


@contextlib.contextmanager
def scoped_authorized_owner_read_tenant(concrete_tenant: Optional[str]):
    """Temporarily apply a validated concrete tenant for authenticated owner reads.

    Restores ``selected_tenant`` on every return and exception. No-op when
    unauthenticated (so unauthenticated direct-port callers keep their
    default-tenant behavior instead of triggering ``bound_tenant`` 403),
    when no concrete tenant is given, or when ``selected_tenant`` already
    matches.
    """
    if not authorization.get() or not concrete_tenant or concrete_tenant == "*":
        yield
        return
    if selected_tenant.get() == concrete_tenant:
        yield
        return
    token = selected_tenant.set(concrete_tenant)
    try:
        yield
    finally:
        selected_tenant.reset(token)


class RuntimeBindingConflictError(RuntimeError):
    """Raised when more than one non-terminal RuntimeBinding exists for a runtime_id."""

    def __init__(self, runtime_id: str, binding_ids: Sequence[str]) -> None:
        self.runtime_id = runtime_id
        self.binding_ids = tuple(sorted({str(bid).strip() for bid in binding_ids if str(bid).strip()}))
        super().__init__(
            f"Runtime {runtime_id!r} has {len(self.binding_ids)} current bindings: {', '.join(self.binding_ids)}"
        )


@dataclass(frozen=True)
class CurrentRuntimeBindingResolution:
    """Structured result of resolving the single current RuntimeBinding.

    ``status`` is one of:
    - ``"found"``: exactly one non-terminal binding matched ``runtime_id`` (and tenant scope)
    - ``"not_found"``: no binding matched ``runtime_id`` (within tenant scope)
    - ``"no_current_binding"``: only terminal/historical bindings matched ``runtime_id``
    - ``"conflict"``: two or more non-terminal bindings matched ``runtime_id``
    - ``"unavailable"``: owner read source is unconfigured or raised an error
    """

    runtime_id: str
    status: str
    binding: Optional[Dict[str, Any]] = None
    current_binding_ids: Tuple[str, ...] = ()
    historical_count: int = 0
    source: str = "unknown"
    error: Optional[str] = None


def _binding_identity(record: Mapping[str, Any]) -> str:
    return str(
        record.get("binding_id")
        or record.get("runtime_binding_id")
        or record.get("id")
        or record.get("runtime_id")
        or ""
    ).strip()


def select_current_runtime_binding(
    records: Sequence[Mapping[str, Any]],
    runtime_id: Optional[str],
    *,
    tenant_id: Optional[str] = None,
    allowed_tenants: Optional[Sequence[str]] = None,
    source: str = "service",
) -> CurrentRuntimeBindingResolution:
    """Deterministically select the single current RuntimeBinding for ``runtime_id``.

    Order-independent across historical/retired predecessors: never picks the
    first matching row when multiple non-terminal bindings exist and never
    returns a terminal binding as current.
    """
    clean_id = str(runtime_id or "").strip()
    if not clean_id:
        return CurrentRuntimeBindingResolution(
            runtime_id="",
            status="not_found",
            source=source,
        )
    matched: List[Dict[str, Any]] = []
    for raw in records:
        if not isinstance(raw, Mapping):
            continue
        rec_runtime_id = str(raw.get("runtime_id") or raw.get("runtimeId") or "").strip()
        if rec_runtime_id != clean_id:
            continue
        if not runtime_binding_matches_tenant(raw, tenant_id=tenant_id, allowed_tenants=allowed_tenants):
            continue
        matched.append(dict(raw))

    if not matched:
        return CurrentRuntimeBindingResolution(
            runtime_id=clean_id,
            status="not_found",
            source=source,
        )

    current = [record for record in matched if not is_terminal_runtime_binding(record)]
    historical_count = len(matched) - len(current)
    if len(current) == 1:
        chosen = current[0]
        chosen_id = _binding_identity(chosen)
        return CurrentRuntimeBindingResolution(
            runtime_id=clean_id,
            status="found",
            binding=chosen,
            current_binding_ids=(chosen_id,) if chosen_id else (),
            historical_count=historical_count,
            source=source,
        )
    if len(current) > 1:
        conflict_ids = tuple(sorted({_binding_identity(record) for record in current if _binding_identity(record)}))
        return CurrentRuntimeBindingResolution(
            runtime_id=clean_id,
            status="conflict",
            current_binding_ids=conflict_ids,
            historical_count=historical_count,
            source=source,
            error=(
                f"Runtime {clean_id} has {len(current)} current bindings"
                + (f" ({', '.join(conflict_ids)})" if conflict_ids else "")
            ),
        )
    return CurrentRuntimeBindingResolution(
        runtime_id=clean_id,
        status="no_current_binding",
        historical_count=historical_count,
        source=source,
    )


class RuntimePort:
    """Narrow read port over the Runtime service's binding/roster surface."""

    def __init__(
        self,
        *,
        store: Optional[Any] = None,
        runtime_bindings_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    ) -> None:
        self._store = store
        self._runtime_bindings_provider = runtime_bindings_provider

    def _get_raw_bindings_with_error(self) -> Tuple[str, List[Dict[str, Any]], Optional[Exception]]:
        try:
            return _cached_port_records_with_error(
                "pcr_runtime_bindings", self, self._store, "list_runtime_bindings", self._runtime_bindings_provider
            )
        except Exception as exc:
            if _is_unconfigured(exc):
                return "missing", [], None
            note_narrow_port_unavailable("pcr_runtime_bindings", exc)
            return "unavailable", [], exc

    def _get_raw_bindings(self) -> Tuple[str, List[Dict[str, Any]]]:
        return _cached_port_records(
            "pcr_runtime_bindings", self, self._store, "list_runtime_bindings", self._runtime_bindings_provider
        )

    @staticmethod
    def _normalize_runtime_binding(record: Mapping[str, Any]) -> Dict[str, Any]:
        item = _deep_copy(record)
        # Runtime Manager owns these identities in binding metadata.
        # Expose the same identities to legacy read DTOs without treating
        # the binding's id as a strategy id or mutating the owner record.
        metadata = item.get("metadata")
        if isinstance(metadata, Mapping):
            for key in ("strategy_id", "persona_id"):
                if not item.get(key) and metadata.get(key):
                    item[key] = metadata[key]
        return item

    def get_surface_status(self) -> Dict[str, Any]:
        source, records = self._get_raw_bindings()
        if source in ("missing", "unavailable"):
            return {
                "status": "unavailable",
                "source": source,
                "message": "Runtime binding store is unavailable or unconfigured.",
            }
        return {
            "status": "ok",
            "source": source,
            "message": None,
        }

    @staticmethod
    def _runtime_id(record: Mapping[str, Any]) -> str:
        return str(
            record.get("runtime_id")
            or record.get("runtime_binding_id")
            or record.get("binding_id")
            or record.get("id")
            or ""
        ).strip()

    def list_runtime_bindings(
        self,
        *,
        deployment_mode: Optional[str] = None,
        version: Optional[str] = None,
        include_market_persona_defaults: bool = False,
    ) -> List[Dict[str, Any]]:
        """List runtime bindings with optional filtering.

        ``include_market_persona_defaults`` is accepted for compatibility with
        composite caller interfaces that layer market defaults separately.
        """
        _, raw = self._get_raw_bindings()
        items = [self._normalize_runtime_binding(r) for r in raw if self._runtime_id(r)]
        if deployment_mode:
            items = [r for r in items if str(r.get("deployment_mode") or "") == deployment_mode]
        if version:
            items = [r for r in items if str(r.get("version") or "") == version]
        return items

    def get_runtime_binding(self, binding_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_id = str(binding_id or "").strip()
        if not clean_id:
            return None
        for record in self.list_runtime_bindings():
            candidate_ids = {
                str(record.get("binding_id") or "").strip(),
                str(record.get("id") or "").strip(),
                str(record.get("runtime_binding_id") or "").strip(),
            }
            if clean_id in candidate_ids and clean_id:
                return record
        return None

    def resolve_current_runtime_binding(
        self,
        runtime_id: Optional[str],
        *,
        tenant_id: Optional[str] = None,
        allowed_tenants: Optional[Sequence[str]] = None,
    ) -> CurrentRuntimeBindingResolution:
        """Resolve the single current binding for ``runtime_id`` with explicit state."""
        clean_id = str(runtime_id or "").strip()
        is_valid, effective_tenant, owner_tenant, _scope_active = resolve_runtime_read_tenant_scope(
            tenant_id=tenant_id,
            allowed_tenants=allowed_tenants,
        )
        if not is_valid:
            return CurrentRuntimeBindingResolution(
                runtime_id=clean_id,
                status="not_found",
                source="scope_rejected",
            )
        with scoped_authorized_owner_read_tenant(owner_tenant):
            source, raw, err = self._get_raw_bindings_with_error()
            if source in ("missing", "unavailable"):
                return CurrentRuntimeBindingResolution(
                    runtime_id=clean_id,
                    status="unavailable",
                    source=source,
                    error=str(err) if err is not None else "Runtime binding store is unavailable or unconfigured.",
                )
            items = [self._normalize_runtime_binding(r) for r in raw if self._runtime_id(r)]
            return select_current_runtime_binding(
                items,
                clean_id,
                tenant_id=effective_tenant,
                allowed_tenants=allowed_tenants,
                source=source,
            )

    def get_runtime_binding_by_runtime_id(self, runtime_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_id = str(runtime_id or "").strip()
        if not clean_id:
            return None
        for record in self.list_runtime_bindings():
            if str(record.get("runtime_id") or "").strip() == clean_id:
                return record
        return None


# ---------------------------------------------------------------------------
# Ranking Projection Port (ACG-02-012) -- pure composition, no raw storage
# ---------------------------------------------------------------------------


def _surface_entry(name: str, reader: Any, read: Callable[[Any], Tuple[str, List[Dict[str, Any]]]]) -> Dict[str, Any]:
    source, _records = read(reader)
    if source in ("missing", "unavailable"):
        return {"status": "unavailable", "source": source, "message": f"{name} reader is unavailable or unconfigured."}
    return {"status": "ok", "source": source, "message": None}


class RankingProjectionPort:
    """Pure DTO/projection composition over ranking, rebalance, allocation,
    containment, and persona-league datasets.

    Each dataset injected here has exactly one named owner/reader; this port
    never persists any of them. It owns only sorting/filtering/derivation
    logic and cross-dataset composition (e.g. building one persona's capital
    ranking view out of separately-owned league, allocation, and containment
    readers).
    """

    def __init__(
        self,
        *,
        rankings_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        ranking_formulas_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        persona_league_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        rebalances_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        capital_allocations_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        containments_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    ) -> None:
        self._rankings_reader = rankings_reader
        self._ranking_formulas_reader = ranking_formulas_reader
        self._persona_league_reader = persona_league_reader
        self._rebalances_reader = rebalances_reader
        self._capital_allocations_reader = capital_allocations_reader
        self._containments_reader = containments_reader

    @staticmethod
    def _read(reader: Optional[Callable[[], List[Dict[str, Any]]]]) -> Tuple[str, List[Dict[str, Any]]]:
        if reader is None:
            return "missing", []
        try:
            records = cached_owner_call(("pcr_reader", id(reader), selected_tenant.get()), reader)
            return "service", [dict(r) for r in (records or [])]
        except Exception as exc:
            if _is_unconfigured(exc):
                return "missing", []
            note_narrow_port_unavailable("pcr_reader", exc)
            return "unavailable", []

    def _surface_readers(self) -> Tuple[Tuple[str, Optional[Callable[[], List[Dict[str, Any]]]]], ...]:
        return (
            ("rankings", self._rankings_reader),
            ("ranking_formulas", self._ranking_formulas_reader),
            ("persona_league", self._persona_league_reader),
            ("rebalances", self._rebalances_reader),
            ("capital_allocations", self._capital_allocations_reader),
            ("containments", self._containments_reader),
        )

    def get_dataset_status(self, dataset: str) -> Dict[str, Any]:
        """Status of exactly one dataset: only that dataset's reader is called."""
        for name, reader in self._surface_readers():
            if name == dataset:
                return _surface_entry(name, reader, self._read)
        raise KeyError(dataset)

    def get_surface_status(self) -> Dict[str, Any]:
        surfaces = {}
        for name, reader in self._surface_readers():
            source, records = self._read(reader)
            if source in ("missing", "unavailable"):
                surfaces[name] = {"status": "unavailable", "source": source, "message": f"{name} reader is unavailable or unconfigured."}
            else:
                surfaces[name] = {"status": "ok", "source": source, "message": None}
        overall = "ok" if all(s["status"] == "ok" for s in surfaces.values()) else (
            "unavailable" if all(s["status"] == "unavailable" for s in surfaces.values()) else "degraded"
        )
        return {"status": overall, "surfaces": surfaces}

    # -- Rankings ---------------------------------------------------------

    @staticmethod
    def _ranking_id(record: Mapping[str, Any]) -> str:
        return str(record.get("ranking_id") or record.get("id") or "").strip()

    def list_rankings(self, *, status: Optional[str] = None) -> List[Dict[str, Any]]:
        _, raw = self._read(self._rankings_reader)
        items = [_deep_copy(r) for r in raw if self._ranking_id(r)]
        if status:
            items = [r for r in items if str(r.get("status") or "") == status]
        return sorted(items, key=lambda x: self._ranking_id(x))

    def get_ranking(self, ranking_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_id = str(ranking_id or "").strip()
        if not clean_id:
            return None
        for ranking in self.list_rankings():
            if self._ranking_id(ranking) == clean_id:
                return ranking
        return None

    def list_ranking_formulas(self, *, status: Optional[str] = None) -> List[Dict[str, Any]]:
        _, raw = self._read(self._ranking_formulas_reader)
        items = [_deep_copy(r) for r in raw]
        if status:
            items = [r for r in items if str(r.get("status") or "") == status]
        return sorted(items, key=lambda x: str(x.get("formula_id") or x.get("id") or ""))

    # -- Persona league -----------------------------------------------------

    @staticmethod
    def _league_persona_id(record: Mapping[str, Any]) -> str:
        return str(record.get("persona_id") or record.get("id") or "").strip()

    def list_persona_league(
        self,
        *,
        market_scope: Optional[str] = None,
        status: Optional[str] = None,
        include_market_persona_defaults: bool = False,
    ) -> List[Dict[str, Any]]:
        """List persona league standings with optional scope and status filtering.

        ``include_market_persona_defaults`` is accepted for compatibility with
        composite caller interfaces that layer market defaults separately.
        """
        _, raw = self._read(self._persona_league_reader)
        items = [_deep_copy(r) for r in raw]
        if market_scope:
            requested = {s.strip().upper() for s in market_scope.split(",") if s.strip()}
            items = [
                item
                for item in items
                if requested.intersection({str(scope).upper() for scope in (item.get("market_scope") or [])})
            ]
        if status:
            requested_statuses = {s.strip().lower() for s in status.split(",") if s.strip()}
            items = [item for item in items if str(item.get("status") or "").lower() in requested_statuses]
        return sorted(
            items,
            key=lambda item: (
                int(item.get("rank") or 9999),
                -float(item.get("league_score") or 0.0),
                self._league_persona_id(item),
            ),
        )

    def get_persona_league_entry(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_id = str(persona_id or "").strip()
        if not clean_id:
            return None
        for entry in self.list_persona_league():
            if self._league_persona_id(entry) == clean_id:
                return entry
        return None

    # -- Rebalances -----------------------------------------------------

    @staticmethod
    def _rebalance_id(record: Mapping[str, Any]) -> str:
        return str(record.get("rebalance_id") or record.get("id") or "").strip()

    def list_rebalances(
        self,
        *,
        status: Optional[str] = None,
        pool_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        _, raw = self._read(self._rebalances_reader)
        items = [_deep_copy(r) for r in raw if self._rebalance_id(r)]
        if status:
            items = [r for r in items if str(r.get("status") or "") == status]
        if pool_id:
            items = [r for r in items if str(r.get("capital_pool_id") or "") == pool_id]
        return sorted(
            items,
            key=lambda x: (_parse_rfc3339(x.get("created_at")) or datetime.min).replace(tzinfo=None),
            reverse=True,
        )

    def get_rebalance(self, rebalance_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_id = str(rebalance_id or "").strip()
        if not clean_id:
            return None
        for item in self.list_rebalances():
            if self._rebalance_id(item) == clean_id:
                return item
        return None

    # -- Capital allocations -----------------------------------------------

    def list_capital_allocations(
        self,
        *,
        capital_pool_id: Optional[str] = None,
        persona_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        _, raw = self._read(self._capital_allocations_reader)
        items = [_deep_copy(r) for r in raw]
        if capital_pool_id:
            items = [r for r in items if str(r.get("capital_pool_id") or "") == capital_pool_id]
        if persona_id:
            items = [r for r in items if str(r.get("persona_id") or "") == persona_id]
        return sorted(
            items,
            key=lambda item: (
                str(item.get("capital_pool_id") or ""),
                str(item.get("persona_id") or ""),
                str(item.get("capital_sleeve_id") or item.get("sleeve_id") or ""),
            ),
        )

    # -- Containments -----------------------------------------------------

    def list_containments(self, *, persona_id: Optional[str] = None) -> List[Dict[str, Any]]:
        _, raw = self._read(self._containments_reader)
        items = [_deep_copy(r) for r in raw]
        if persona_id:
            items = [r for r in items if str(r.get("persona_id") or "") == persona_id]
        return sorted(
            items,
            key=lambda item: str(
                item.get("executed_at")
                or item.get("updated_at")
                or item.get("applied_at")
                or item.get("created_at")
                or ""
            ),
            reverse=True,
        )

    def get_persona_containment(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not persona_id:
            return None
        items = self.list_containments(persona_id=str(persona_id))
        return items[0] if items else None

    # -- Composition --------------------------------------------------------

    def build_persona_capital_ranking_view(self, persona_id: Optional[str]) -> Dict[str, Any]:
        """Compose a single persona's ranking/capital view from independently-
        owned readers. This is pure DTO composition -- no dataset here is
        written or cached by this port; every field comes straight from an
        injected reader's current snapshot.
        """
        clean_id = str(persona_id or "").strip()
        league_entry = self.get_persona_league_entry(clean_id) if clean_id else None
        allocations = self.list_capital_allocations(persona_id=clean_id) if clean_id else []
        containment = self.get_persona_containment(clean_id) if clean_id else None
        return {
            "persona_id": clean_id or None,
            "league_entry": league_entry,
            "capital_allocations": allocations,
            "active_containment": containment,
            "is_contained": containment is not None
            and str((containment or {}).get("status") or "").lower() not in ("released", "resolved", "cleared"),
        }


# ---------------------------------------------------------------------------
# Evolution Projection Port (ACG-02-012) -- pure composition, no raw storage
# ---------------------------------------------------------------------------

class EvolutionProjectionPort:
    """Pure DTO/projection composition over Evolution program/decision datasets.

    Mirrors the derived-run/derived-candidate projection already used by the
    read store, but as pure composition over injected readers: no state is
    owned or persisted here.
    """

    def __init__(
        self,
        *,
        evolution_programs_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        evolution_decisions_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        evolution_qualification_reader: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> None:
        self._evolution_programs_reader = evolution_programs_reader
        self._evolution_decisions_reader = evolution_decisions_reader
        self._evolution_qualification_reader = evolution_qualification_reader

    @staticmethod
    def _read(reader: Optional[Callable[[], List[Dict[str, Any]]]]) -> Tuple[str, List[Dict[str, Any]]]:
        if reader is None:
            return "missing", []
        try:
            records = cached_owner_call(("pcr_reader", id(reader), selected_tenant.get()), reader)
            return "service", [dict(r) for r in (records or [])]
        except Exception as exc:
            if _is_unconfigured(exc):
                return "missing", []
            note_narrow_port_unavailable("pcr_reader", exc)
            return "unavailable", []

    def _surface_readers(self) -> Tuple[Tuple[str, Optional[Callable[[], List[Dict[str, Any]]]]], ...]:
        return (
            ("evolution_programs", self._evolution_programs_reader),
            ("evolution_decisions", self._evolution_decisions_reader),
        )

    def get_dataset_status(self, dataset: str) -> Dict[str, Any]:
        """Status of exactly one dataset: only that dataset's reader is called."""
        for name, reader in self._surface_readers():
            if name == dataset:
                return _surface_entry(name, reader, self._read)
        raise KeyError(dataset)

    def get_surface_status(self) -> Dict[str, Any]:
        surfaces = {}
        for name, reader in self._surface_readers():
            source, records = self._read(reader)
            if source in ("missing", "unavailable"):
                surfaces[name] = {"status": "unavailable", "source": source, "message": f"{name} reader is unavailable or unconfigured."}
            else:
                surfaces[name] = {"status": "ok", "source": source, "message": None}
        overall = "ok" if all(s["status"] == "ok" for s in surfaces.values()) else (
            "unavailable" if all(s["status"] == "unavailable" for s in surfaces.values()) else "degraded"
        )
        return {"status": overall, "surfaces": surfaces}

    @staticmethod
    def _program_id(record: Mapping[str, Any]) -> str:
        return str(record.get("program_id") or record.get("id") or "").strip()

    def list_evolution_programs(self, *, status: Optional[str] = None) -> List[Dict[str, Any]]:
        if self._evolution_programs_reader is None:
            raise ActionUnavailableError("Evolution programs reader is unconfigured", downstream_status=503)
        try:
            raw = self._evolution_programs_reader()
        except (ActionUnavailableError, HTTPException):
            raise
        except Exception as exc:
            raise ActionUnavailableError(f"Evolution programs reader failed: {exc}", downstream_status=503) from exc
        items = [_deep_copy(r) for r in (raw or []) if self._program_id(r)]
        if status:
            items = [r for r in items if str(r.get("status") or "") == status]
        return sorted(
            items,
            key=lambda x: (_parse_rfc3339(x.get("created_at")) or datetime.min).replace(tzinfo=None),
            reverse=True,
        )

    def get_evolution_qualification(
        self, *, limit: int, offset: int, qualified: Optional[bool]
    ) -> Dict[str, Any]:
        """Last program-qualification report from the Evolution owner (read-only)."""
        if self._evolution_qualification_reader is None:
            raise ActionUnavailableError("Evolution qualification reader is unconfigured", downstream_status=503)
        query: Dict[str, Any] = {"limit": limit, "offset": offset}
        if qualified is not None:
            query["qualified"] = "true" if qualified else "false"
        try:
            report = self._evolution_qualification_reader(query)
        except (ActionUnavailableError, HTTPException):
            raise
        except Exception as exc:
            raise ActionUnavailableError(f"Evolution qualification reader failed: {exc}", downstream_status=503) from exc
        if not isinstance(report, dict):
            raise ActionUnavailableError("Evolution qualification report is malformed", downstream_status=503)
        return _deep_copy(report)

    def get_evolution_program(self, program_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_id = str(program_id or "").strip()
        if not clean_id:
            return None
        for program in self.list_evolution_programs():
            if self._program_id(program) == clean_id:
                return program
        return None

    def list_evolution_decisions(
        self,
        *,
        action_type: Optional[str] = None,
        risk_level: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if self._evolution_decisions_reader is None:
            raise ActionUnavailableError("Evolution decisions reader is unconfigured", downstream_status=503)
        try:
            raw = self._evolution_decisions_reader()
        except (ActionUnavailableError, HTTPException):
            raise
        except Exception as exc:
            raise ActionUnavailableError(f"Evolution decisions reader failed: {exc}", downstream_status=503) from exc

        items = []
        for r in (raw or []):
            d = dict(r)
            meta = d.get("metadata") or {}
            if "program_id" in meta and not d.get("program_id"):
                d["program_id"] = meta["program_id"]
            if "resolved_at" in meta and not d.get("resolved_at"):
                d["resolved_at"] = meta["resolved_at"]
            projected = {**d, **DomainGovernancePort.project_evolution_decision(d)}
            items.append(projected)

        if action_type:
            items = [r for r in items if str(r.get("action_type") or "") == action_type]
        if risk_level:
            items = [r for r in items if str(r.get("risk_level") or "") == risk_level]
        if status:
            items = [r for r in items if str(r.get("status") or "") == status]

        return items

    def list_evolution_program_runs(self, program_id: Optional[str]) -> List[Dict[str, Any]]:
        """Pure derived projection: an evolution program's decisions,
        reshaped as run summaries. Composes two independently-owned readers;
        stores nothing of its own.
        """
        clean_id = str(program_id or "").strip()
        if not clean_id or not self.get_evolution_program(clean_id):
            return []
        related = [d for d in self.list_evolution_decisions() if str(d.get("program_id") or "") == clean_id]
        return [
            {
                "run_id": d.get("decision_id", d.get("id", "")),
                "program_id": clean_id,
                "status": d.get("status", "unknown"),
                "started_at": d.get("created_at"),
                "completed_at": d.get("resolved_at"),
                "score": d.get("score"),
                "artifact_ref": d.get("artifact_ref"),
            }
            for d in related
        ]

    def list_evolution_program_candidates(self, program_id: Optional[str]) -> List[Dict[str, Any]]:
        """Pure derived projection: pending decisions for a program, reshaped
        as candidate summaries.
        """
        clean_id = str(program_id or "").strip()
        if not clean_id or not self.get_evolution_program(clean_id):
            return []
        related = [
            d
            for d in self.list_evolution_decisions(status="pending")
            if str(d.get("program_id") or "") == clean_id
        ]
        return [
            {
                "candidate_id": d.get("decision_id", d.get("id", "")),
                "program_id": clean_id,
                "status": "pending",
                "score": d.get("score"),
                "proposed_at": d.get("created_at"),
            }
            for d in related
        ]


# ---------------------------------------------------------------------------
# Combined Persona/Capital/Deployment/Runtime Domain Port
# ---------------------------------------------------------------------------

class PersonaCapitalRuntimeDomainPort:
    """Consolidated domain port for Persona, Capital, Deployment, Runtime
    reads, and Ranking/Evolution projections.

    All reads route through injected sub-ports, each of which is itself
    constructed from injected stores/readers. This facade owns no storage
    and performs no writes; any future write-shaped verb must be added as a
    call into an injected ``command_api`` callable, never local persistence.
    """

    def __init__(
        self,
        *,
        persona_port: Optional[PersonaFleetPort] = None,
        capital_port: Optional[CapitalPoolPort] = None,
        deployment_port: Optional[DeploymentPlanPort] = None,
        runtime_port: Optional[RuntimePort] = None,
        ranking_port: Optional[RankingProjectionPort] = None,
        evolution_port: Optional[EvolutionProjectionPort] = None,
    ) -> None:
        self.persona = persona_port or PersonaFleetPort()
        self.capital = capital_port or CapitalPoolPort()
        self.deployment = deployment_port or DeploymentPlanPort()
        self.runtime = runtime_port or RuntimePort()
        self.ranking = ranking_port or RankingProjectionPort()
        self.evolution = evolution_port or EvolutionProjectionPort()

    # Persona delegates
    def list_personas(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona.list_personas(**kwargs)

    def read_personas(self, **kwargs: Any) -> PersonaListRead:
        return self.persona.read_personas(**kwargs)

    def get_persona(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona.get_persona(persona_id)

    def list_operational_personas(self) -> List[Dict[str, Any]]:
        return self.persona.list_operational_personas()

    # Capital delegates
    def list_capital_pools(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.capital.list_capital_pools(**kwargs)

    def get_capital_pool(self, pool_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.capital.get_capital_pool(pool_id)

    def list_bindings(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.capital.list_bindings(**kwargs)

    def get_binding(self, binding_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.capital.get_binding(binding_id)

    def get_bindings_for_pool(self, pool_id: Optional[str]) -> List[Dict[str, Any]]:
        return self.capital.get_bindings_for_pool(pool_id)

    def get_bindings_for_persona(self, persona_id: Optional[str]) -> List[Dict[str, Any]]:
        return self.capital.get_bindings_for_persona(persona_id)

    def read_bindings_for_persona(self, persona_id: Optional[str]) -> List[Dict[str, Any]]:
        return self.capital.read_bindings_for_persona(persona_id)

    # Deployment delegates
    def list_deployment_plans(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.deployment.list_deployment_plans(**kwargs)

    def get_deployment_plan(self, plan_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.deployment.get_deployment_plan(plan_id)

    # Runtime delegates
    def list_runtime_bindings(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.runtime.list_runtime_bindings(**kwargs)

    def get_runtime_binding(self, binding_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.runtime.get_runtime_binding(binding_id)

    def resolve_current_runtime_binding(
        self,
        runtime_id: Optional[str],
        *,
        tenant_id: Optional[str] = None,
        allowed_tenants: Optional[Sequence[str]] = None,
    ) -> CurrentRuntimeBindingResolution:
        return self.runtime.resolve_current_runtime_binding(
            runtime_id,
            tenant_id=tenant_id,
            allowed_tenants=allowed_tenants,
        )

    def get_runtime_binding_by_runtime_id(self, runtime_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.runtime.get_runtime_binding_by_runtime_id(runtime_id)

    # Evolution delegates
    def get_evolution_qualification(self, **kwargs: Any) -> Dict[str, Any]:
        return self.evolution.get_evolution_qualification(**kwargs)

    # Ranking delegates
    def list_rankings(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.ranking.list_rankings(**kwargs)

    def get_ranking(self, ranking_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.ranking.get_ranking(ranking_id)

    def list_ranking_formulas(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.ranking.list_ranking_formulas(**kwargs)

    def list_persona_league(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.ranking.list_persona_league(**kwargs)

    def get_persona_league_entry(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.ranking.get_persona_league_entry(persona_id)

    def list_rebalances(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.ranking.list_rebalances(**kwargs)

    def get_rebalance(self, rebalance_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.ranking.get_rebalance(rebalance_id)

    def list_capital_allocations(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.ranking.list_capital_allocations(**kwargs)

    def list_containments(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.ranking.list_containments(**kwargs)

    def get_persona_containment(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.ranking.get_persona_containment(persona_id)

    def build_persona_capital_ranking_view(self, persona_id: Optional[str]) -> Dict[str, Any]:
        return self.ranking.build_persona_capital_ranking_view(persona_id)

    # Evolution delegates
    def list_evolution_programs(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.evolution.list_evolution_programs(**kwargs)

    def get_evolution_program(self, program_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.evolution.get_evolution_program(program_id)

    def list_evolution_decisions(
        self,
        *,
        action_type: Optional[str] = None,
        risk_level: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        return self.evolution.list_evolution_decisions(
            action_type=action_type,
            risk_level=risk_level,
            status=status,
        )

    def list_evolution_program_runs(self, program_id: Optional[str]) -> List[Dict[str, Any]]:
        return self.evolution.list_evolution_program_runs(program_id)

    def list_evolution_program_candidates(self, program_id: Optional[str]) -> List[Dict[str, Any]]:
        return self.evolution.list_evolution_program_candidates(program_id)

    def get_surface_status(self) -> Dict[str, Any]:
        return {
            "persona": self.persona.get_surface_status(),
            "capital": self.capital.get_surface_status(),
            "deployment": self.deployment.get_surface_status(),
            "runtime": self.runtime.get_surface_status(),
            "ranking": self.ranking.get_surface_status(),
            "evolution": self.evolution.get_surface_status(),
        }


CompositePersonaCapitalRuntimePort = PersonaCapitalRuntimeDomainPort
InMemoryPersonaCapitalRuntimePort = PersonaCapitalRuntimeDomainPort


def create_persona_capital_runtime_port(
    *,
    persona_port: Optional[PersonaFleetPort] = None,
    capital_port: Optional[CapitalPoolPort] = None,
    deployment_port: Optional[DeploymentPlanPort] = None,
    runtime_port: Optional[RuntimePort] = None,
    ranking_port: Optional[RankingProjectionPort] = None,
    evolution_port: Optional[EvolutionProjectionPort] = None,
) -> PersonaCapitalRuntimeDomainPort:
    """Create a consolidated PersonaCapitalRuntimeDomainPort."""
    return PersonaCapitalRuntimeDomainPort(
        persona_port=persona_port,
        capital_port=capital_port,
        deployment_port=deployment_port,
        runtime_port=runtime_port,
        ranking_port=ranking_port,
        evolution_port=evolution_port,
    )


def create_in_memory_persona_capital_runtime_port(
    *,
    personas: Optional[List[Dict[str, Any]]] = None,
    capital_pools: Optional[List[Dict[str, Any]]] = None,
    bindings: Optional[List[Dict[str, Any]]] = None,
    deployment_plans: Optional[List[Dict[str, Any]]] = None,
    runtime_bindings: Optional[List[Dict[str, Any]]] = None,
    rankings: Optional[List[Dict[str, Any]]] = None,
    ranking_formulas: Optional[List[Dict[str, Any]]] = None,
    persona_league: Optional[List[Dict[str, Any]]] = None,
    rebalances: Optional[List[Dict[str, Any]]] = None,
    capital_allocations: Optional[List[Dict[str, Any]]] = None,
    containments: Optional[List[Dict[str, Any]]] = None,
    evolution_programs: Optional[List[Dict[str, Any]]] = None,
    evolution_decisions: Optional[List[Dict[str, Any]]] = None,
    evolution_qualification_reader: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    **kwargs: Any,
) -> PersonaCapitalRuntimeDomainPort:
    """Create an in-memory PersonaCapitalRuntimeDomainPort for testing."""
    persona_p = PersonaFleetPort(records_provider=lambda: list(personas or []))
    capital_p = CapitalPoolPort(
        pools_provider=lambda: list(capital_pools or []),
        bindings_provider=lambda: list(bindings or []),
    )
    deploy_p = DeploymentPlanPort(plans_provider=lambda: list(deployment_plans or []))
    runtime_p = RuntimePort(runtime_bindings_provider=lambda: list(runtime_bindings or []))
    ranking_p = RankingProjectionPort(
        rankings_reader=lambda: list(rankings or []),
        ranking_formulas_reader=lambda: list(ranking_formulas or []),
        persona_league_reader=lambda: list(persona_league or []),
        rebalances_reader=lambda: list(rebalances or []),
        capital_allocations_reader=lambda: list(capital_allocations or []),
        containments_reader=lambda: list(containments or []),
    )
    evolution_p = EvolutionProjectionPort(
        evolution_programs_reader=lambda: list(evolution_programs or []),
        evolution_decisions_reader=lambda: list(evolution_decisions or []),
        evolution_qualification_reader=evolution_qualification_reader,
    )
    return PersonaCapitalRuntimeDomainPort(
        persona_port=persona_p,
        capital_port=capital_p,
        deployment_port=deploy_p,
        runtime_port=runtime_p,
        ranking_port=ranking_p,
        evolution_port=evolution_p,
    )


__all__ = [
    "PersonaFleetPort",
    "CapitalPoolPort",
    "DeploymentPlanPort",
    "RuntimePort",
    "CurrentRuntimeBindingResolution",
    "RuntimeBindingConflictError",
    "TERMINAL_RUNTIME_BINDING_STATUSES",
    "is_terminal_runtime_binding",
    "runtime_binding_tenant_id",
    "runtime_binding_matches_tenant",
    "select_current_runtime_binding",
    "RankingProjectionPort",
    "EvolutionProjectionPort",
    "PersonaMutationPort",
    "PersonaCapitalRuntimeDomainPort",
    "CompositePersonaCapitalRuntimePort",
    "InMemoryPersonaCapitalRuntimePort",
    "create_persona_capital_runtime_port",
    "create_in_memory_persona_capital_runtime_port",
    "PERSONA_OPERATIONAL_LIFECYCLE_STATES",
]
