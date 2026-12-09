"""Governed Library data-source entitlement (fail-closed, never allow-all).

Allowed data sources are derived only from the verified identity: ``agora:data:<source_id>`` capability/permission
strings and explicit ``data_sources`` / ``data_owner_scopes`` claims.  A wildcard (``*``) is never honoured, and a
source must also be a known registry data source to be granted.  No claims => empty allowlist => deny.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, FrozenSet, Iterable, Optional, Set

from ..identity.scope import _CAPABILITY_CLAIM_PATHS, _claim_strings, _claims, _split_values, _claim_value

DATA_PERMISSION_PREFIX = "agora:data:"
_SOURCE_CLAIM_PATHS = ("data_sources", "dataSources", "data_owner_scopes", "dataOwnerScopes")
_SOURCE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")


def claimed_data_sources(identity: Any) -> FrozenSet[str]:
    """Data-source ids the verified identity is entitled to (no wildcard, syntactically valid ids only)."""
    claims = _claims(identity)
    found: Set[str] = set()
    for value in _claim_strings(claims, _CAPABILITY_CLAIM_PATHS):
        if value.startswith(DATA_PERMISSION_PREFIX):
            found.add(value[len(DATA_PERMISSION_PREFIX):])
    for path in _SOURCE_CLAIM_PATHS:
        found.update(_split_values(_claim_value(claims, path)))
    return frozenset(s for s in found if s != "*" and _SOURCE_ID_RE.fullmatch(s))


def make_governed_library_entitlement_provider(
    known_sources: Callable[[], Iterable[str]],
) -> Callable[..., Set[str]]:
    """Provider ``(tenant_id, user_id, *, claimed_sources=()) -> allowed``: claimed ∩ registry-known; errors deny."""

    def provider(tenant_id: str, user_id: str, *, claimed_sources: Iterable[str] = ()) -> Set[str]:
        if not tenant_id or not user_id:
            return set()
        try:
            known = {str(s) for s in known_sources()}
        except Exception:
            logging.getLogger(__name__).exception("library entitlement registry unavailable; denying")
            return set()
        return {s for s in claimed_sources if s in known}

    provider.accepts_claimed_sources = True  # type: ignore[attr-defined]
    return provider
