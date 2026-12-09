"""Default governed Factor owner callbacks (fail-closed, no synthetic fallback).

* rule lookup   -> Registry owner ``/api/registry/entries/{id}`` (alpha_template entries carry
  ``metadata.alpha_template.{expression,parameters}``), read as the caller principal.
* entitlement   -> governed feature catalogue (``services.registry.factor_rule``): a dataset is
  entitled only if the catalogue governs it and the principal is authenticated.
* dataset reader-> source-ingest owner ``GET /api/source-ingest/snapshots/latest``; a dataset is
  returned only when the owner payload carries the dated, point-in-time series the evaluator
  requires. Anything missing/unreachable returns ``None`` (adapter -> unavailable).

Every callback raises/returns ``None`` on any error; none ever fabricates data.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional
from urllib.parse import quote, urlencode


def _owner_reads() -> Any:
    from ...core import owner_reads
    return owner_reads


def make_default_factor_rule_lookup(
    read_entry: Optional[Callable[[str, str], Any]] = None,
) -> Callable[..., Optional[Dict[str, Any]]]:
    def lookup(*, tenant_id: str, user_id: str, rule_ref: str) -> Optional[Dict[str, Any]]:
        if not tenant_id or not user_id or not rule_ref:
            return None
        reader = read_entry or _owner_reads().read_registry_entry
        entry = reader(rule_ref, tenant_id)
        if not isinstance(entry, dict) or not entry:
            return None
        tpl = (entry.get("metadata") or {}).get("alpha_template")
        if not isinstance(tpl, dict) or "expression" not in tpl:
            return None
        version = entry.get("version")
        if not isinstance(version, str) or not version.strip():
            return None
        return {
            "rule_version": version,
            "expression": tpl["expression"],
            "parameters": dict(tpl.get("parameters") or {}),
        }

    return lookup


def make_default_factor_entitlement(
    governed_datasets: Optional[Callable[[], Any]] = None,
) -> tuple[Callable[..., Any], Callable[..., Any]]:
    def _datasets() -> frozenset:
        if governed_datasets is not None:
            return frozenset(governed_datasets())
        from services.registry import factor_rule as fr
        return frozenset(d.dataset for d in fr.list_feature_definitions())

    def check(*, tenant_id: str, user_id: str, dataset_ref: str) -> Any:
        if not tenant_id or not user_id or dataset_ref not in _datasets():
            return False
        return {"entitled": True, "scope": "governed_feature_catalogue:v1"}

    def scope(*, tenant_id: str, user_id: str, dataset_ref: str) -> Any:
        import hashlib
        fields = sorted(
            f"{d.dataset}.{d.field}:{d.min_availability_lag}"
            for d in __import__("services.registry.factor_rule", fromlist=["x"]).list_feature_definitions()
            if d.dataset == dataset_ref
        ) if governed_datasets is None else []
        return {"catalogue_digest": hashlib.sha256("|".join(fields).encode()).hexdigest()}

    return check, scope


_REQUIRED_KEYS = ("timestamps", "inputs", "dataset_version", "unit", "adjustment")


def make_default_factor_dataset_reader(
    fetch_json: Optional[Callable[[str], Any]] = None,
) -> Callable[..., Optional[Dict[str, Any]]]:
    def reader(*, tenant_id: str, user_id: str, dataset_ref: str, instrument: str,
               frequency: str, limit: int = 504, **_kw: Any) -> Optional[Dict[str, Any]]:
        if not tenant_id or not user_id or not instrument:
            return None
        if fetch_json is not None:
            fetch = fetch_json
        else:
            orr = _owner_reads()
            auth = orr.authorization.get()
            if not auth:
                return None
            base = orr.get_base_url("PANTHEON_SOURCE_INGEST_API_URL", "PANTHEON_SOURCE_INGEST_URL")
            token = auth.removeprefix("Bearer ")

            def fetch(path: str) -> Any:
                return orr.http_request_json(base + path, auth_token=token, tenant_id=tenant_id)

        qs = urlencode({"symbol": instrument, "frequency": frequency,
                        "min_closes": max(1, min(int(limit), 504))})
        body = fetch(f"/api/source-ingest/snapshots/latest?{qs}")
        # Only an owner payload that already carries a complete dated PIT dataset is usable;
        # bare closes (no per-bar timestamps/PIT policy) are never reconstructed or guessed.
        ds = body.get("factor_dataset") if isinstance(body, dict) else None
        if not isinstance(ds, dict) or any(not ds.get(k) for k in _REQUIRED_KEYS):
            return None
        return ds

    return reader
