"""Governed live providers for the ``factor_series`` widget (fail-closed).

The BFF owns no factor rule or market data; it delegates to injected governed
backends (registry rule store, entitled dataset reader). Missing backend => None,
which the adapter maps to an unavailable response.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional

RuleLookup = Callable[..., Optional[Dict[str, Any]]]
DatasetReader = Callable[..., Optional[Dict[str, Any]]]
EntitlementCheck = Callable[..., bool]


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
            "parameters": dict(rule.get("parameters") or {}),
        }


class GovernedFactorDatasetProvider:
    def __init__(self, reader: DatasetReader, is_entitled: EntitlementCheck) -> None:
        self._reader = reader
        self._is_entitled = is_entitled

    def get_inputs(self, *, tenant_id: str, user_id: str, dataset_ref: str, **kw: Any) -> Optional[Dict[str, Any]]:
        try:
            entitled = bool(self._is_entitled(tenant_id=tenant_id, user_id=user_id, dataset_ref=dataset_ref))
        except Exception:  # fail closed: entitlement errors deny
            entitled = False
        if not entitled:
            raise PermissionError(dataset_ref)
        try:
            return self._reader(tenant_id=tenant_id, user_id=user_id, dataset_ref=dataset_ref, **kw)
        except Exception:  # fail closed: reader errors mean unavailable
            return None
