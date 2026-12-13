"""Governed live providers for the ``factor_series`` widget (fail-closed).

The BFF owns no factor rule or market data; it delegates to injected governed
backends (registry rule store, entitled dataset reader). Missing backend => None,
which the adapter maps to an unavailable response.

Entitlement is re-checked on EVERY query before any cache lookup via
``check_entitlement``, which returns an immutable ``entitlement_scope_hash``
binding the authenticated principal, dataset, and active entitlement revision.
"""
from __future__ import annotations

from contextvars import ContextVar
import hashlib
import json
from typing import Any, Callable, Dict, Mapping, Optional

# Set only by the authenticated HTTP handler. TradingDataService copies this
# request context into the bounded provider pool, including for cache checks.
factor_identity: ContextVar[Any] = ContextVar("factor_identity", default=None)

RuleLookup = Callable[..., Optional[Dict[str, Any]]]
DatasetReader = Callable[..., Optional[Dict[str, Any]]]
EntitlementCheck = Callable[..., Any]
EntitlementScopeFn = Callable[..., Any]
DatasetMetadataReader = Callable[..., Optional[Dict[str, Any]]]


def compute_entitlement_scope_hash(
    *,
    tenant_id: str,
    user_id: str,
    dataset_ref: str,
    scope_detail: Any = None,
) -> str:
    """Deterministic sha256 binding principal + dataset + active entitlement scope/revision."""
    payload = {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "dataset_ref": dataset_ref,
        "scope": scope_detail if scope_detail is not None else "entitled:v1",
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


class GovernedFactorRuleProvider:
    def __init__(self, rule_lookup: RuleLookup) -> None:
        self._lookup = rule_lookup

    def get_rule(self, *, tenant_id: str, user_id: str, rule_ref: str) -> Optional[Dict[str, Any]]:
        try:
            rule = self._lookup(tenant_id=tenant_id, user_id=user_id, rule_ref=rule_ref)
        except Exception:  # fail closed: a backend error is "no rule", never a raise
            return None
        if not rule or "expression" not in rule:
            return None
        return {
            "rule_version": rule.get("rule_version"),
            "expression": rule["expression"],
            **({"inputs": rule["inputs"]} if "inputs" in rule else {}),
            "parameters": dict(rule.get("parameters") or {}),
        }


class GovernedFactorDatasetProvider:
    def __init__(
        self,
        reader: DatasetReader,
        is_entitled: EntitlementCheck,
        *,
        entitlement_scope: Optional[EntitlementScopeFn] = None,
        dataset_metadata: Optional[DatasetMetadataReader] = None,
    ) -> None:
        self._reader = reader
        self._is_entitled = is_entitled
        self._entitlement_scope = entitlement_scope
        self._dataset_metadata = dataset_metadata

    def check_entitlement(
        self,
        *,
        tenant_id: str,
        user_id: str,
        dataset_ref: str,
    ) -> str:
        """Fail-closed entitlement check returning an immutable ``entitlement_scope_hash``.

        Raises ``PermissionError`` whenever the principal is denied or the entitlement
        backend fails. Never caches entitlement decisions across calls.
        """
        scope_detail: Any = None
        try:
            res = self._is_entitled(
                tenant_id=tenant_id, user_id=user_id, dataset_ref=dataset_ref
            )
            if isinstance(res, Mapping):
                entitled = bool(res.get("entitled"))
                if "entitlement_scope_hash" in res and isinstance(res["entitlement_scope_hash"], str):
                    scope_detail = res["entitlement_scope_hash"]
                else:
                    scope_detail = {
                        k: v for k, v in res.items() if k != "entitled"
                    } or "entitled:v1"
            else:
                entitled = bool(res)
        except Exception:  # fail closed: entitlement errors deny
            entitled = False
        if not entitled:
            raise PermissionError(dataset_ref)

        if self._entitlement_scope is not None:
            try:
                extra = self._entitlement_scope(
                    tenant_id=tenant_id, user_id=user_id, dataset_ref=dataset_ref
                )
            except Exception as exc:  # fail closed: scope lookup error denies
                raise PermissionError(dataset_ref) from exc
            if extra is not None:
                scope_detail = extra if scope_detail is None else {"check": scope_detail, "scope": extra}

        return compute_entitlement_scope_hash(
            tenant_id=tenant_id,
            user_id=user_id,
            dataset_ref=dataset_ref,
            scope_detail=scope_detail,
        )

    def get_dataset_metadata(
        self,
        *,
        tenant_id: str,
        user_id: str,
        dataset_ref: str,
        instrument: str,
        frequency: str,
        cutoff: str,
        expected_scope_hash: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Re-check entitlement and optionally resolve lightweight immutable snapshot identity."""
        principal = dict(tenant_id=tenant_id, user_id=user_id, dataset_ref=dataset_ref)
        revision = self.check_entitlement(**principal)
        if expected_scope_hash is not None and revision != expected_scope_hash:
            raise PermissionError(dataset_ref)
        if self._dataset_metadata is None:
            return None
        try:
            meta = self._dataset_metadata(
                tenant_id=tenant_id,
                user_id=user_id,
                dataset_ref=dataset_ref,
                instrument=instrument,
                frequency=frequency,
                cutoff=cutoff,
            )
        except Exception:
            return None
        if self.check_entitlement(**principal) != revision:
            raise PermissionError(dataset_ref)
        return dict(meta) if isinstance(meta, Mapping) else None

    def get_inputs(
        self,
        *,
        tenant_id: str,
        user_id: str,
        dataset_ref: str,
        expected_scope_hash: Optional[str] = None,
        **kw: Any,
    ) -> Optional[Dict[str, Any]]:
        principal = dict(tenant_id=tenant_id, user_id=user_id, dataset_ref=dataset_ref)
        revision = self.check_entitlement(**principal)
        if expected_scope_hash is not None and revision != expected_scope_hash:
            raise PermissionError(dataset_ref)
        try:
            result = self._reader(**principal, **kw)
            # The grant can be withdrawn while waiting on the Source owner.
            if self.check_entitlement(**principal) != revision:
                raise PermissionError(dataset_ref)
            return result
        except PermissionError:
            raise
        except Exception:  # fail closed: reader errors mean unavailable
            return None
