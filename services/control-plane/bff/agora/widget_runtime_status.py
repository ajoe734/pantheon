"""Context-authorized Agora Widget Plugin runtime status read operation.

Implements SD_FREEZE_PLUGIN_RUNTIME.md v2.3 §5.2 (`widget_runtime.status.query`):
  * ``POST /bff/agora/widget-runtime/status`` — strict ``PluginRuntimeStatusRequestV1`` ->
    ``PluginRuntimeStatusResponseV1`` (HTTP 200 ``full`` / ``unchanged``, no 304).
  * ``GET /bff/agora/widget-runtime/status`` — context-authorized query-parameter read
    returning ``PluginArtifactManifestV1`` identity, ``registry_release``, revocation state,
    ``issued_at``, ``lease_seconds=120``, and the same per-widget authorization/tombstone
    decisions.

Both routes share the exact same fail-closed engine:
  * Authenticated caller + Agora tenant/user scope required (no caller body overrides).
  * Canonical Workspace / proposal / Library context authorized before disclosing status
    (unauthorized or missing private context is masked as 404).
  * Exact context revision checked (409 on stale/mismatched revision).
  * Library installation and preview lineage derived server-side; Library release
    tombstones (``publication_state == 'revoked'``) immediately yield ``blocked_revoked`` /
    ``LIBRARY_RELEASE_REVOKED``.
  * Missing or unreachable plugin/context/Library authority fails closed with HTTP 503.
  * Every check is read-only: zero receipts, revisions, audits, or background jobs created.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response

from ..models import ErrorCode
from .identity.scope import AgoraScopeResolutionError, resolve_agora_user_scope
from .trading_room.library_repository import (
    LibraryRepository,
    MemoryLibraryRepository,
    PostgresLibraryRepository,
)
from .trading_room.library_store import is_library_preview_record
from .trading_room.transaction import postgres_transaction
from .trading_room.routes.common import (
    _proposal_etag,
    _revision_proposal_etag,
    _workspace_etag,
)
from .widget_registry import RegistryPinError, approved_plugin_release, resolve_registry_pin
from .widget_runtime_records import (
    CURRENT_PLUGIN_HOST_API_VERSION,
    PluginRuntimeRecordStore,
    _canonical_json_bytes,
    _format_utc,
    _parse_utc,
)

_logger = logging.getLogger(__name__)

PLUGIN_STATUS_LEASE_SECONDS = 120
MAX_STATUS_REQUEST_BYTES = 32 * 1024
MAX_STATUS_RESPONSE_BYTES = 64 * 1024
MAX_WIDGET_IDS = 64
STATUS_RATE_LIMIT_PER_HOUR = 120
STATUS_RATE_LIMIT_WINDOW_SECONDS = 3600
STATUS_EXECUTION_DEADLINE_SECONDS = 5.0
_MAX_RATE_LIMIT_PRINCIPALS = 10_000

_SHA256_PREFIXED_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
_PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$")

_SPECS_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "specs", "agora"))
_PLUGIN_SCHEMA_PATH = os.path.join(_SPECS_DIR, "v3_1", "plugin_v1.schema.json")
_REQUEST_VALIDATOR_CACHE: Optional[Any] = None
_RESPONSE_VALIDATOR_CACHE: Optional[Any] = None

_POST_CONTEXT_KINDS = frozenset({"workspace", "workspace_proposal", "widget_revision_proposal"})
_GET_CONTEXT_KINDS = frozenset({"workspace", "workspace_proposal", "widget_revision_proposal", "library_release"})


def _load_plugin_schema_doc() -> Dict[str, Any]:
    with open(_PLUGIN_SCHEMA_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def _request_validator():
    global _REQUEST_VALIDATOR_CACHE
    if _REQUEST_VALIDATOR_CACHE is None:
        import jsonschema

        root = _load_plugin_schema_doc()
        _REQUEST_VALIDATOR_CACHE = jsonschema.Draft7Validator(
            {
                "$schema": root["$schema"],
                "definitions": root["definitions"],
                "$ref": "#/definitions/PluginRuntimeStatusRequestV1",
            }
        )
    return _REQUEST_VALIDATOR_CACHE


def _response_validator():
    global _RESPONSE_VALIDATOR_CACHE
    if _RESPONSE_VALIDATOR_CACHE is None:
        import jsonschema

        root = _load_plugin_schema_doc()
        _RESPONSE_VALIDATOR_CACHE = jsonschema.Draft7Validator(
            {
                "$schema": root["$schema"],
                "definitions": root["definitions"],
                "$ref": "#/definitions/PluginRuntimeStatusResponseV1",
            }
        )
    return _RESPONSE_VALIDATOR_CACHE


# ── Bounded per-principal rolling-hour admission limiter ────────────────────

class PluginStatusRateLimiter:
    """Bounded rolling-window rate limiter (120 req/hour/principal, LRU-capped map)."""

    def __init__(
        self,
        *,
        limit: int = STATUS_RATE_LIMIT_PER_HOUR,
        window_seconds: int = STATUS_RATE_LIMIT_WINDOW_SECONDS,
        max_principals: int = _MAX_RATE_LIMIT_PRINCIPALS,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limit = max(1, int(limit))
        self._window = max(1, int(window_seconds))
        self._max_principals = max(1, int(max_principals))
        self._monotonic = monotonic_fn
        self._lock = threading.Lock()
        self._buckets: "OrderedDict[Tuple[str, str], Deque[float]]" = OrderedDict()

    def admit(self, tenant_id: str, user_id: str) -> Tuple[bool, int]:
        """Return ``(admitted, retry_after_seconds)``."""
        now = self._monotonic()
        cutoff = now - self._window
        key = (tenant_id, user_id)
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                while len(self._buckets) >= self._max_principals:
                    self._buckets.popitem(last=False)
                bucket = deque()
                self._buckets[key] = bucket
            else:
                self._buckets.move_to_end(key)
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self._limit:
                oldest = bucket[0]
                retry_after = max(1, int((oldest + self._window - now) + 0.999))
                return False, retry_after
            bucket.append(now)
            return True, 0


# ── Typed status service exceptions ─────────────────────────────────────────

class WidgetRuntimeStatusError(Exception):
    def __init__(
        self,
        status_code: int,
        code: ErrorCode,
        message: str,
        reason: str,
        *,
        precondition_failed: Optional[str] = None,
        suggestion: Optional[str] = None,
        details_extra: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.reason = reason
        self.precondition_failed = precondition_failed
        self.suggestion = suggestion
        self.details_extra = details_extra or {}
        self.headers = headers or {}


# ── Helpers for widget & lineage extraction ─────────────────────────────────

def _extract_widgets_from_views(views: Any) -> Dict[str, Dict[str, Any]]:
    widgets: Dict[str, Dict[str, Any]] = {}
    if not isinstance(views, list):
        return widgets
    for view in views:
        if not isinstance(view, dict):
            continue
        for widget in view.get("widgets") or []:
            if not isinstance(widget, dict):
                continue
            wid = str(widget.get("widget_id") or widget.get("id") or "").strip()
            if wid:
                widgets[wid] = widget
    return widgets


def _extract_widgets_from_library_payload(payload: Any) -> Dict[str, Dict[str, Any]]:
    if not isinstance(payload, dict):
        return {}
    if isinstance(payload.get("views"), list):
        return _extract_widgets_from_views(payload.get("views"))
    wid = str(payload.get("widget_id") or payload.get("id") or "").strip()
    if wid:
        return {wid: payload}
    return {}


def _extract_widget_from_revision_proposal(proposal: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    for key in ("proposedWidget", "proposed_widget", "widgetSpec", "widget_spec", "widget"):
        candidate = proposal.get(key)
        if isinstance(candidate, dict):
            wid = str(
                candidate.get("widget_id")
                or candidate.get("id")
                or proposal.get("widgetId")
                or proposal.get("widget_id")
                or ""
            ).strip()
            if wid:
                return {wid: candidate}
    return {}


def _is_plugin_widget(widget: Dict[str, Any]) -> bool:
    mode = widget.get("render_mode") or widget.get("renderMode")
    return mode == "plugin" or isinstance(widget.get("plugin"), dict)


def _widget_library_refs(widget: Dict[str, Any]) -> Set[str]:
    refs: Set[str] = set()
    for key in ("library_release_id", "libraryReleaseId"):
        val = widget.get(key)
        if isinstance(val, str) and val.strip():
            refs.add(val.strip())
    origin = widget.get("library_origin") or widget.get("libraryOrigin") or widget.get("origin")
    if isinstance(origin, dict):
        for key in ("release_id", "releaseId"):
            val = origin.get(key)
            if isinstance(val, str) and val.strip():
                refs.add(val.strip())
    dep_pins = widget.get("dependency_pins") or widget.get("dependencyPins")
    if isinstance(dep_pins, dict):
        lib = dep_pins.get("library")
        if isinstance(lib, dict):
            for key in ("release_id", "releaseId"):
                val = lib.get(key)
                if isinstance(val, str) and val.strip():
                    refs.add(val.strip())
    return refs


def _revision_matches(supplied: str, current: str) -> bool:
    s = str(supplied or "").strip()
    c = str(current or "").strip()
    if not s or not c:
        return False
    return s == c or s == c.strip('"')


def _library_release_etag(release: Dict[str, Any]) -> str:
    rid = str(release.get("release_id") or "")
    sha = str(release.get("content_sha256") or "")[:12]
    return f'"lib-release:{rid}:{sha}"'


def _library_release_readable(
    *,
    release: Dict[str, Any],
    asset: Optional[Dict[str, Any]],
    grants: Iterable[Dict[str, Any]],
    tenant_id: str,
    user_id: str,
    roles: Sequence[str],
    groups: Sequence[str],
) -> bool:
    if str(release.get("tenant_id") or "") != tenant_id:
        return False
    if asset is None or str(asset.get("tenant_id") or "") != tenant_id:
        return False
    if asset.get("status") == "deleted_tombstone":
        return False
    if asset.get("owner_user_id") == user_id or release.get("publisher_user_id") == user_id:
        return True
    if release.get("visibility") == "tenant_published":
        return True
    principals = {("user", user_id)} | {("role", r) for r in roles} | {("group", g) for g in groups}
    return any(
        g.get("asset_id") == asset.get("asset_id")
        and g.get("tenant_id") == tenant_id
        and not g.get("revoked_at")
        and (g.get("principal_type"), g.get("principal_id")) in principals
        for g in grants
    )


def _identity_roles_and_groups(identity: Any) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    raw_roles: Any = getattr(identity, "roles", None)
    if raw_roles is None and isinstance(identity, dict):
        raw_roles = identity.get("roles")
    roles = tuple(sorted({str(r).strip() for r in (raw_roles or []) if str(r).strip()}))

    claims = getattr(identity, "claims", None)
    if claims is None and isinstance(identity, dict):
        claims = identity.get("claims") or identity
    raw_groups = claims.get("groups") if isinstance(claims, dict) else None
    groups = tuple(sorted({str(g).strip() for g in (raw_groups or []) if str(g).strip()}))
    return roles, groups


# ── Core Read Orchestrator ──────────────────────────────────────────────────

class WidgetRuntimeStatusService:
    """Context-authorized plugin status evaluator (no mutations, fail-closed)."""

    def __init__(
        self,
        *,
        trading_room_store: Optional[Any],
        plugin_record_store: Optional[PluginRuntimeRecordStore],
        utc_now: Callable[[], str],
        registry_pin_resolver: Optional[Callable[[Any, Any], Tuple[Dict[str, Any], str]]] = None,
        rate_limiter: Optional[PluginStatusRateLimiter] = None,
        supported_host_api_version: str = CURRENT_PLUGIN_HOST_API_VERSION,
        lease_seconds: int = PLUGIN_STATUS_LEASE_SECONDS,
        execution_deadline_seconds: float = STATUS_EXECUTION_DEADLINE_SECONDS,
        library_repository: Optional[LibraryRepository] = None,
        uow_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._trading_room_store = trading_room_store
        self._plugin_record_store = plugin_record_store
        self._utc_now = utc_now
        self._resolve_registry_pin = registry_pin_resolver or resolve_registry_pin
        self._rate_limiter = rate_limiter or PluginStatusRateLimiter()
        self._supported_host_api_version = supported_host_api_version
        self._lease_seconds = min(int(lease_seconds), PLUGIN_STATUS_LEASE_SECONDS)
        self._execution_deadline_seconds = float(execution_deadline_seconds)
        self._library_repository = library_repository
        self._uow_factory = uow_factory

    def _require_authorities(self) -> Tuple[Any, PluginRuntimeRecordStore]:
        if self._trading_room_store is None or self._plugin_record_store is None:
            raise WidgetRuntimeStatusError(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Widget runtime status authority is unavailable",
                "plugin_status_authority_unavailable",
                precondition_failed="widget_runtime_status_authority",
            )
        return self._trading_room_store, self._plugin_record_store

    def _check_rate_limit(self, tenant_id: str, user_id: str) -> None:
        admitted, retry_after = self._rate_limiter.admit(tenant_id, user_id)
        if not admitted:
            raise WidgetRuntimeStatusError(
                429,
                ErrorCode.RATE_LIMITED,
                "Widget runtime status request rate limit exceeded",
                "plugin_status_rate_limited",
                details_extra={"retry_after_seconds": retry_after},
                headers={"Retry-After": str(retry_after)},
            )

    def _resolve_library_access(self, store: Any) -> Tuple[LibraryRepository, Callable[[], Any]]:
        is_pg = bool(getattr(store, "schema", None) and getattr(store, "_connect", None))
        if self._library_repository is not None:
            repo = self._library_repository
        elif is_pg:
            repo = PostgresLibraryRepository(store.schema, connect=store._connect)
        else:
            repo = MemoryLibraryRepository(store)

        if self._uow_factory is not None:
            uow_factory = self._uow_factory
        elif is_pg:
            uow_factory = lambda _c=store._connect: postgres_transaction(_c)
        else:
            uow_factory = store.transaction
        return repo, uow_factory

    def _read_library_snapshot(
        self,
        store: Any,
        tenant_id: str,
        *,
        user_id: Optional[str] = None,
        release_ids: Iterable[str] = (),
        revision_ids: Iterable[str] = (),
        include_user_installations: bool = False,
        include_release_revisions: Iterable[str] = (),
        include_release_access: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            repo, uow_factory = self._resolve_library_access(store)
            with uow_factory():
                installations: Dict[str, Dict[str, Any]] = {}
                target_release_ids: Set[str] = {
                    str(rid).strip() for rid in release_ids if str(rid).strip()
                }
                access_release_id = str(include_release_access or "").strip()
                if access_release_id:
                    target_release_ids.add(access_release_id)

                if include_user_installations and user_id:
                    for ins in repo.list_installations_for_user(tenant_id, user_id):
                        if str(ins.get("tenant_id") or "") != tenant_id:
                            continue
                        ins_id = str(ins.get("installation_id") or "").strip()
                        if ins_id:
                            installations[ins_id] = ins
                        if ins.get("status") not in ("uninstalled", "retired"):
                            rid = str(ins.get("release_id") or "").strip()
                            if rid:
                                target_release_ids.add(rid)

                releases: Dict[str, Dict[str, Any]] = {}
                for rid in sorted(target_release_ids):
                    rel = repo.get_release(rid)
                    if rel is not None and str(rel.get("tenant_id") or "") == tenant_id:
                        releases[rid] = rel

                target_revision_ids: Set[str] = {
                    str(rev_id).strip() for rev_id in revision_ids if str(rev_id).strip()
                }
                revision_release_ids: Set[str] = {
                    str(rid).strip() for rid in include_release_revisions if str(rid).strip()
                }
                if access_release_id:
                    revision_release_ids.add(access_release_id)
                for rid in sorted(revision_release_ids):
                    rel = releases.get(rid)
                    if rel is not None:
                        rev_id = str(rel.get("revision_id") or "").strip()
                        if rev_id:
                            target_revision_ids.add(rev_id)

                revisions: Dict[str, Dict[str, Any]] = {}
                for rev_id in sorted(target_revision_ids):
                    rev = repo.get_revision(rev_id)
                    if rev is not None and str(rev.get("tenant_id") or "") == tenant_id:
                        revisions[rev_id] = rev

                assets: Dict[str, Dict[str, Any]] = {}
                grants: Dict[str, Dict[str, Any]] = {}
                if access_release_id and access_release_id in releases:
                    asset_id = str(releases[access_release_id].get("asset_id") or "").strip()
                    if asset_id:
                        asset = repo.get_asset(asset_id)
                        if asset is not None and str(asset.get("tenant_id") or "") == tenant_id:
                            assets[asset_id] = asset
                        for g in repo.list_grants_for_asset(asset_id):
                            if str(g.get("tenant_id") or "") != tenant_id:
                                continue
                            gid = str(g.get("grant_id") or "").strip()
                            if gid:
                                grants[gid] = g

                return {
                    "assets": assets,
                    "revisions": revisions,
                    "releases": releases,
                    "grants": grants,
                    "installations": installations,
                }
        except Exception as exc:
            _logger.exception("widget_runtime_status failed to read Library authority")
            raise WidgetRuntimeStatusError(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Library lifecycle authority is unavailable",
                "plugin_status_authority_unavailable",
                precondition_failed="library_lifecycle_authority",
            ) from exc

    def _resolve_context(
        self,
        *,
        store: Any,
        tenant_id: str,
        user_id: str,
        roles: Tuple[str, ...],
        groups: Tuple[str, ...],
        context_kind: str,
        context_id: str,
        context_revision: str,
    ) -> Tuple[str, Dict[str, Dict[str, Any]], Dict[str, Set[str]], Dict[str, bool], Dict[str, Dict[str, Any]]]:
        """Authorize the canonical context and derive widgets + server-side Library lineage.

        Returns ``(canonical_revision, widgets_by_id, widget_release_ids, widget_revoked_install, library_releases)``.
        """
        widget_release_ids: Dict[str, Set[str]] = {}
        widget_revoked_install: Dict[str, bool] = {}

        def _collect_workspace_install_lineage(ws_id: str, lib_installations: Dict[str, Dict[str, Any]]) -> None:
            for ins in lib_installations.values():
                if (
                    str(ins.get("tenant_id") or "") != tenant_id
                    or str(ins.get("recipient_user_id") or "") != user_id
                    or str(ins.get("workspace_id") or "") != ws_id
                ):
                    continue
                if ins.get("status") in ("uninstalled", "retired"):
                    continue
                rid = str(ins.get("release_id") or "").strip()
                is_revoked_ins = ins.get("status") == "revoked_blocked"
                for wid in ins.get("installed_widget_ids") or []:
                    w = str(wid or "").strip()
                    if not w:
                        continue
                    if rid:
                        widget_release_ids.setdefault(w, set()).add(rid)
                    if is_revoked_ins:
                        widget_revoked_install[w] = True

        if context_kind == "workspace":
            try:
                rec = store.get_workspace_record(context_id)
            except Exception as exc:
                _logger.exception("widget_runtime_status failed reading workspace")
                raise WidgetRuntimeStatusError(
                    503,
                    ErrorCode.DEPENDENCY_UNAVAILABLE,
                    "Workspace context authority is unavailable",
                    "plugin_status_authority_unavailable",
                ) from exc
            if (
                rec is None
                or str(rec.get("tenant_id") or "") != tenant_id
                or str(rec.get("user_id") or "") != user_id
            ):
                raise WidgetRuntimeStatusError(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Authorized context not found",
                    "plugin_status_context_not_found",
                )
            workspace = rec.get("workspace") or {}
            current_rev = _workspace_etag(workspace)
            if not _revision_matches(context_revision, current_rev):
                raise WidgetRuntimeStatusError(
                    409,
                    ErrorCode.RESOURCE_CONFLICT,
                    "Context revision has changed; reload the context before rechecking status",
                    "plugin_status_context_changed",
                    details_extra={"current_revision": current_rev},
                )
            widgets = _extract_widgets_from_views(workspace.get("views"))
            inline_release_ids: Set[str] = set()
            for wid, wspec in widgets.items():
                refs = _widget_library_refs(wspec)
                if refs:
                    widget_release_ids.setdefault(wid, set()).update(refs)
                    inline_release_ids.update(refs)
            lib_snap = self._read_library_snapshot(
                store,
                tenant_id,
                user_id=user_id,
                release_ids=inline_release_ids,
                include_user_installations=True,
            )
            _collect_workspace_install_lineage(context_id, lib_snap["installations"])
            return current_rev, widgets, widget_release_ids, widget_revoked_install, lib_snap["releases"]

        if context_kind == "workspace_proposal":
            try:
                rec = store.get_workspace_proposal_record(context_id)
            except Exception as exc:
                _logger.exception("widget_runtime_status failed reading workspace_proposal")
                raise WidgetRuntimeStatusError(
                    503,
                    ErrorCode.DEPENDENCY_UNAVAILABLE,
                    "Workspace proposal authority is unavailable",
                    "plugin_status_authority_unavailable",
                ) from exc
            if (
                rec is None
                or str(rec.get("tenant_id") or "") != tenant_id
                or str(rec.get("user_id") or "") != user_id
            ):
                raise WidgetRuntimeStatusError(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Authorized context not found",
                    "plugin_status_context_not_found",
                )
            proposal = rec.get("proposal") or {}
            current_rev = _proposal_etag(proposal)
            if not _revision_matches(context_revision, current_rev):
                raise WidgetRuntimeStatusError(
                    409,
                    ErrorCode.RESOURCE_CONFLICT,
                    "Context revision has changed; reload the context before rechecking status",
                    "plugin_status_context_changed",
                    details_extra={"current_revision": current_rev},
                )
            widgets = _extract_widgets_from_views(proposal.get("views"))
            gmeta = rec.get("generation_meta") or {}
            ws_id = str(gmeta.get("workspaceId") or proposal.get("workspaceId") or "").strip()
            target_release_ids: Set[str] = set()
            target_revision_ids: Set[str] = set()
            include_release_revisions: List[str] = []
            for wspec in widgets.values():
                target_release_ids.update(_widget_library_refs(wspec))
            is_preview = is_library_preview_record(rec)
            preview_rid = ""
            preview_rev_id = ""
            if is_preview:
                preview = gmeta.get("library_preview") or {}
                preview_rid = str(preview.get("release_id") or "").strip()
                preview_rev_id = str(preview.get("revision_id") or "").strip()
                if preview_rid:
                    target_release_ids.add(preview_rid)
                if preview_rev_id:
                    target_revision_ids.add(preview_rev_id)
                elif preview_rid:
                    include_release_revisions.append(preview_rid)
            lib_snap = self._read_library_snapshot(
                store,
                tenant_id,
                user_id=user_id,
                release_ids=target_release_ids,
                revision_ids=target_revision_ids,
                include_user_installations=bool(ws_id),
                include_release_revisions=include_release_revisions,
            )
            lib_releases: Dict[str, Dict[str, Any]] = lib_snap["releases"]
            lib_revisions: Dict[str, Dict[str, Any]] = lib_snap["revisions"]
            if ws_id:
                _collect_workspace_install_lineage(ws_id, lib_snap["installations"])
            if is_preview:
                if not preview_rev_id and preview_rid and preview_rid in lib_releases:
                    preview_rev_id = str(lib_releases[preview_rid].get("revision_id") or "")
                rev_obj = lib_revisions.get(preview_rev_id) if preview_rev_id else None
                if isinstance(rev_obj, dict):
                    for wid, wspec in _extract_widgets_from_library_payload(rev_obj.get("canonical_payload")).items():
                        widgets.setdefault(wid, wspec)
                if preview_rid:
                    for wid in widgets:
                        widget_release_ids.setdefault(wid, set()).add(preview_rid)
            extra_release_ids: Set[str] = set()
            for wid, wspec in widgets.items():
                refs = _widget_library_refs(wspec)
                if refs:
                    widget_release_ids.setdefault(wid, set()).update(refs)
                    extra_release_ids.update(r for r in refs if r not in lib_releases)
            if extra_release_ids:
                extra_snap = self._read_library_snapshot(store, tenant_id, release_ids=extra_release_ids)
                lib_releases.update(extra_snap["releases"])
            return current_rev, widgets, widget_release_ids, widget_revoked_install, lib_releases

        if context_kind == "widget_revision_proposal":
            try:
                rec = store.get_widget_revision_proposal_record(context_id)
            except Exception as exc:
                _logger.exception("widget_runtime_status failed reading widget_revision_proposal")
                raise WidgetRuntimeStatusError(
                    503,
                    ErrorCode.DEPENDENCY_UNAVAILABLE,
                    "Widget revision proposal authority is unavailable",
                    "plugin_status_authority_unavailable",
                ) from exc
            if (
                rec is None
                or str(rec.get("tenant_id") or "") != tenant_id
                or str(rec.get("user_id") or "") != user_id
            ):
                raise WidgetRuntimeStatusError(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Authorized context not found",
                    "plugin_status_context_not_found",
                )
            proposal = rec.get("proposal") or {}
            current_rev = _revision_proposal_etag(proposal)
            if not _revision_matches(context_revision, current_rev):
                raise WidgetRuntimeStatusError(
                    409,
                    ErrorCode.RESOURCE_CONFLICT,
                    "Context revision has changed; reload the context before rechecking status",
                    "plugin_status_context_changed",
                    details_extra={"current_revision": current_rev},
                )
            widgets = _extract_widget_from_revision_proposal(proposal)
            ws_id = str(proposal.get("workspaceId") or "").strip()
            inline_release_ids = set()
            for wid, wspec in widgets.items():
                refs = _widget_library_refs(wspec)
                if refs:
                    widget_release_ids.setdefault(wid, set()).update(refs)
                    inline_release_ids.update(refs)
            lib_snap = self._read_library_snapshot(
                store,
                tenant_id,
                user_id=user_id,
                release_ids=inline_release_ids,
                include_user_installations=bool(ws_id),
            )
            if ws_id:
                _collect_workspace_install_lineage(ws_id, lib_snap["installations"])
            return current_rev, widgets, widget_release_ids, widget_revoked_install, lib_snap["releases"]

        if context_kind == "library_release":
            lib_snap = self._read_library_snapshot(
                store,
                tenant_id,
                include_release_access=context_id,
            )
            lib_releases = lib_snap["releases"]
            lib_assets = lib_snap["assets"]
            lib_grants = lib_snap["grants"]
            lib_revisions = lib_snap["revisions"]
            rel = lib_releases.get(context_id)
            asset = lib_assets.get(str(rel.get("asset_id") or "")) if rel else None
            if rel is None or not _library_release_readable(
                release=rel,
                asset=asset,
                grants=lib_grants.values(),
                tenant_id=tenant_id,
                user_id=user_id,
                roles=roles,
                groups=groups,
            ):
                raise WidgetRuntimeStatusError(
                    404,
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Authorized context not found",
                    "plugin_status_context_not_found",
                )
            current_rev = _library_release_etag(rel)
            if not (
                _revision_matches(context_revision, current_rev)
                or context_revision == str(rel.get("content_sha256") or "")
                or context_revision == str(rel.get("release_version") or "")
            ):
                raise WidgetRuntimeStatusError(
                    409,
                    ErrorCode.RESOURCE_CONFLICT,
                    "Context revision has changed; reload the context before rechecking status",
                    "plugin_status_context_changed",
                    details_extra={"current_revision": current_rev},
                )
            rev_obj = lib_revisions.get(str(rel.get("revision_id") or ""))
            widgets = (
                _extract_widgets_from_library_payload(rev_obj.get("canonical_payload"))
                if isinstance(rev_obj, dict)
                else {}
            )
            for wid in widgets:
                widget_release_ids.setdefault(wid, set()).add(context_id)
            return current_rev, widgets, widget_release_ids, widget_revoked_install, lib_releases

        raise WidgetRuntimeStatusError(
            422,
            ErrorCode.VALIDATION_FAILED,
            f"Unsupported context kind: {context_kind!r}",
            "plugin_status_invalid_request",
        )

    def evaluate(
        self,
        *,
        tenant_id: str,
        user_id: str,
        scope_id: str,
        roles: Tuple[str, ...],
        groups: Tuple[str, ...],
        context_kind: str,
        context_id: str,
        context_revision: str,
        widget_ids: Optional[Sequence[str]],
        known_status_revision: Optional[str] = None,
        include_extended_details: bool = False,
    ) -> Tuple[Dict[str, Any], str]:
        """Evaluate plugin status for the authorized context; return ``(data, etag)``."""
        store, record_store = self._require_authorities()
        self._check_rate_limit(tenant_id, user_id)

        canonical_rev, widgets, widget_release_ids, widget_revoked_install, lib_releases = self._resolve_context(
            store=store,
            tenant_id=tenant_id,
            user_id=user_id,
            roles=roles,
            groups=groups,
            context_kind=context_kind,
            context_id=context_id,
            context_revision=context_revision,
        )

        if widget_ids is None:
            derived = sorted(wid for wid, wspec in widgets.items() if _is_plugin_widget(wspec))
            if not derived:
                raise WidgetRuntimeStatusError(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    "widget_ids is required when the context contains no plugin widgets",
                    "plugin_status_invalid_request",
                )
            if len(derived) > MAX_WIDGET_IDS:
                raise WidgetRuntimeStatusError(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    f"Context exceeds maximum {MAX_WIDGET_IDS} widgets per status query; specify widget_ids",
                    "plugin_status_invalid_request",
                )
            sorted_widget_ids = derived
        else:
            sorted_widget_ids = sorted(widget_ids)

        # Collect plugin lookup keys across all requested widgets so we read them in one snapshot.
        lookup_keys: List[Tuple[str, str]] = []
        for wid in sorted_widget_ids:
            w = widgets.get(wid)
            if not isinstance(w, dict):
                continue
            pblock = w.get("plugin")
            if isinstance(pblock, dict):
                pid = pblock.get("plugin_id")
                pver = pblock.get("plugin_version")
                if isinstance(pid, str) and pid and isinstance(pver, str) and pver:
                    lookup_keys.append((pid, pver))

        try:
            release_states = record_store.get_release_states(lookup_keys) if lookup_keys else {}
        except Exception as exc:
            _logger.exception("widget_runtime_status failed reading canonical plugin release state")
            raise WidgetRuntimeStatusError(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Canonical plugin release-state authority is unavailable",
                "plugin_status_authority_unavailable",
                precondition_failed="plugin_release_state_authority",
            ) from exc

        # Evaluate each widget deterministically in sorted widget_id order.
        strict_items: List[Dict[str, Any]] = []
        extended_items: List[Dict[str, Any]] = []
        underlying_release_revs: Dict[str, int] = {}
        underlying_library_states: Dict[str, str] = {}
        registry_releases_seen: Dict[str, str] = {}

        for wid in sorted_widget_ids:
            item, ext, rel_rev_pair, lib_state_pairs, reg_pair = self._evaluate_one_widget(
                widget_id=wid,
                widget=widgets.get(wid),
                release_states=release_states,
                linked_library_release_ids=sorted(widget_release_ids.get(wid, set())),
                revoked_installation=bool(widget_revoked_install.get(wid, False)),
                library_releases=lib_releases,
            )
            strict_items.append(item)
            extended_items.append(ext)
            if rel_rev_pair is not None:
                underlying_release_revs[rel_rev_pair[0]] = rel_rev_pair[1]
            for lrid, lstate in lib_state_pairs:
                underlying_library_states[lrid] = lstate
            if reg_pair is not None:
                registry_releases_seen[reg_pair[0]] = reg_pair[1]

        request_identity = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "scope_id": scope_id,
            "context": {
                "kind": context_kind,
                "id": context_id,
                "revision": canonical_rev,
            },
            "widget_ids": sorted_widget_ids,
        }
        request_hash = "sha256:" + hashlib.sha256(_canonical_json_bytes(request_identity)).hexdigest()

        policy_digest = hashlib.sha256(
            _canonical_json_bytes({"roles": list(roles), "groups": list(groups)})
        ).hexdigest()
        status_material = {
            "request_hash": request_hash,
            "items": strict_items,
            "release_revisions": underlying_release_revs,
            "library_states": underlying_library_states,
            "policy_digest": policy_digest,
        }
        status_revision = "sha256:" + hashlib.sha256(_canonical_json_bytes(status_material)).hexdigest()

        checked_dt = _parse_utc(self._utc_now())
        checked_at = _format_utc(checked_dt)
        valid_until = _format_utc(checked_dt + timedelta(seconds=self._lease_seconds))

        unchanged = known_status_revision is not None and known_status_revision == status_revision
        mode = "unchanged" if unchanged else "full"

        data: Dict[str, Any] = {
            "status_version": "1.0",
            "mode": mode,
            "context_revision": canonical_rev,
            "request_hash": request_hash,
            "status_revision": status_revision,
            "checked_at": checked_at,
            "valid_until": valid_until,
        }
        if mode == "full":
            data["items"] = extended_items if include_extended_details else strict_items

        if include_extended_details:
            data["issued_at"] = checked_at
            data["lease_seconds"] = self._lease_seconds
            if len(registry_releases_seen) == 1:
                rv, rc = next(iter(registry_releases_seen.items()))
                data["registry_release"] = {"registry_version": rv, "registry_checksum": rc}
            else:
                data["registry_release"] = None
            data["registry_releases"] = [
                {"registry_version": rv, "registry_checksum": rc}
                for rv, rc in sorted(registry_releases_seen.items())
            ]
        else:
            # Fail-closed internal self-check against frozen PluginRuntimeStatusResponseV1 schema.
            schema_errs = list(_response_validator().iter_errors(data))
            if schema_errs:
                _logger.error("PluginRuntimeStatusResponseV1 self-check failed: %s", schema_errs[0].message)
                raise WidgetRuntimeStatusError(
                    503,
                    ErrorCode.DEPENDENCY_UNAVAILABLE,
                    "Widget runtime status response validation failed",
                    "plugin_status_authority_unavailable",
                )

        if len(_canonical_json_bytes(data)) > MAX_STATUS_RESPONSE_BYTES:
            raise WidgetRuntimeStatusError(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Widget runtime status response exceeded 64 KiB cap",
                "plugin_status_authority_unavailable",
            )

        etag = f'"plugin-status:{status_revision.split(":", 1)[1]}"'
        return data, etag

    def _evaluate_one_widget(
        self,
        *,
        widget_id: str,
        widget: Optional[Dict[str, Any]],
        release_states: Dict[Tuple[str, str], Dict[str, Any]],
        linked_library_release_ids: Sequence[str],
        revoked_installation: bool,
        library_releases: Dict[str, Dict[str, Any]],
    ) -> Tuple[
        Dict[str, Any],
        Dict[str, Any],
        Optional[Tuple[str, int]],
        List[Tuple[str, str]],
        Optional[Tuple[str, str]],
    ]:
        lib_state_pairs: List[Tuple[str, str]] = []
        library_revoked = bool(revoked_installation)
        library_missing = False
        for lrid in linked_library_release_ids:
            rel = library_releases.get(lrid)
            if rel is None:
                library_missing = True
                lib_state_pairs.append((lrid, "missing"))
                continue
            pstate = str(rel.get("publication_state") or "unknown")
            lib_state_pairs.append((lrid, pstate))
            if pstate == "revoked":
                library_revoked = True

        def _make_out(
            *,
            plugin_id: Optional[str],
            plugin_version: Optional[str],
            artifact_digest: Optional[str],
            host_api_version: Optional[str],
            decision: str,
            reason_code: Optional[str],
            release_rec: Optional[Dict[str, Any]] = None,
            reg_pair: Optional[Tuple[str, str]] = None,
        ):
            strict = {
                "widget_id": widget_id,
                "plugin_id": plugin_id,
                "plugin_version": plugin_version,
                "artifact_digest": artifact_digest,
                "host_api_version": host_api_version,
                "decision": decision,
                "reason_code": reason_code,
            }
            ext = {
                **strict,
                "registry_release": (
                    {"registry_version": reg_pair[0], "registry_checksum": reg_pair[1]}
                    if reg_pair is not None
                    else (
                        {
                            "registry_version": release_rec["registry_version"],
                            "registry_checksum": release_rec["registry_checksum"],
                        }
                        if release_rec is not None
                        else None
                    )
                ),
                "revocation": {
                    "revoked": decision == "blocked_revoked",
                    "state": release_rec["state"] if release_rec is not None else None,
                    "state_revision": release_rec["state_revision"] if release_rec is not None else None,
                    "reason_code": reason_code if decision == "blocked_revoked" else None,
                    "revoked_at": release_rec["revoked_at"] if release_rec is not None else None,
                    "library_revoked": library_revoked,
                },
                "artifact_manifest": (
                    copy.deepcopy(release_rec["artifact_manifest"]) if release_rec is not None else None
                ),
            }
            rel_rev_pair = (
                (f"{release_rec['plugin_id']}@{release_rec['plugin_version']}", int(release_rec["state_revision"]))
                if release_rec is not None
                else None
            )
            return strict, ext, rel_rev_pair, lib_state_pairs, reg_pair

        if not isinstance(widget, dict):
            return _make_out(
                plugin_id=None,
                plugin_version=None,
                artifact_digest=None,
                host_api_version=None,
                decision="unavailable",
                reason_code="ARTIFACT_UNAVAILABLE",
            )

        render_mode = widget.get("render_mode") or widget.get("renderMode")
        plugin_block = widget.get("plugin")
        if render_mode != "plugin" or not isinstance(plugin_block, dict):
            return _make_out(
                plugin_id=None,
                plugin_version=None,
                artifact_digest=None,
                host_api_version=None,
                decision="unavailable",
                reason_code="ARTIFACT_UNAVAILABLE",
            )

        raw_pid = plugin_block.get("plugin_id")
        raw_pver = plugin_block.get("plugin_version")
        raw_digest = plugin_block.get("artifact_digest")
        raw_host_api = plugin_block.get("host_api_version")

        pid = raw_pid if isinstance(raw_pid, str) and _PLUGIN_ID_RE.fullmatch(raw_pid) else None
        pver = raw_pver if isinstance(raw_pver, str) and _SEMVER_RE.fullmatch(raw_pver) else None
        digest = raw_digest if isinstance(raw_digest, str) and _SHA256_PREFIXED_RE.fullmatch(raw_digest) else None
        host_api = raw_host_api if isinstance(raw_host_api, str) and 1 <= len(raw_host_api) <= 64 else None

        if not (pid and pver and digest and host_api):
            return _make_out(
                plugin_id=pid,
                plugin_version=pver,
                artifact_digest=digest,
                host_api_version=host_api,
                decision="blocked_incompatible",
                reason_code="REGISTRY_MISMATCH",
            )

        release_rec = release_states.get((pid, pver))

        # Revocation tombstones take precedence over everything else.
        if release_rec is not None and release_rec.get("state") == "revoked":
            return _make_out(
                plugin_id=pid,
                plugin_version=pver,
                artifact_digest=digest,
                host_api_version=host_api,
                decision="blocked_revoked",
                reason_code="PLUGIN_RELEASE_REVOKED",
                release_rec=release_rec,
            )

        if library_revoked:
            return _make_out(
                plugin_id=pid,
                plugin_version=pver,
                artifact_digest=digest,
                host_api_version=host_api,
                decision="blocked_revoked",
                reason_code="LIBRARY_RELEASE_REVOKED",
                release_rec=release_rec,
            )

        if library_missing:
            return _make_out(
                plugin_id=pid,
                plugin_version=pver,
                artifact_digest=digest,
                host_api_version=host_api,
                decision="unavailable",
                reason_code="DEPENDENCY_UNAVAILABLE",
                release_rec=release_rec,
            )

        # Cross-check dependency_pins.plugin if present.
        dep_pins = widget.get("dependency_pins") or widget.get("dependencyPins") or {}
        if isinstance(dep_pins, dict):
            pin_plugin = dep_pins.get("plugin")
            if pin_plugin is not None:
                if not isinstance(pin_plugin, dict) or any(
                    pin_plugin.get(k) != plugin_block.get(k)
                    for k in ("plugin_id", "plugin_version", "artifact_digest", "host_api_version")
                ):
                    return _make_out(
                        plugin_id=pid,
                        plugin_version=pver,
                        artifact_digest=digest,
                        host_api_version=host_api,
                        decision="blocked_incompatible",
                        reason_code="REGISTRY_MISMATCH",
                        release_rec=release_rec,
                    )

        # Resolve pinned Registry release (exact bytes).
        reg_pin = dep_pins.get("registry") if isinstance(dep_pins, dict) else None
        reg_version = (
            widget.get("registry_version")
            or widget.get("registryVersion")
            or (reg_pin.get("version") if isinstance(reg_pin, dict) else None)
        )
        reg_checksum = (
            widget.get("registry_checksum")
            or widget.get("registryChecksum")
            or (reg_pin.get("checksum") if isinstance(reg_pin, dict) else None)
        )
        if isinstance(reg_pin, dict):
            if reg_pin.get("version") != reg_version or reg_pin.get("checksum") != reg_checksum:
                return _make_out(
                    plugin_id=pid,
                    plugin_version=pver,
                    artifact_digest=digest,
                    host_api_version=host_api,
                    decision="blocked_incompatible",
                    reason_code="REGISTRY_MISMATCH",
                    release_rec=release_rec,
                )

        try:
            reg_entries, resolved_checksum = self._resolve_registry_pin(reg_version, reg_checksum)
        except RegistryPinError:
            return _make_out(
                plugin_id=pid,
                plugin_version=pver,
                artifact_digest=digest,
                host_api_version=host_api,
                decision="blocked_incompatible",
                reason_code="REGISTRY_MISMATCH",
                release_rec=release_rec,
            )
        except Exception as exc:
            _logger.exception("widget_runtime_status failed resolving Registry pin")
            raise WidgetRuntimeStatusError(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Widget Registry pin authority is unavailable",
                "plugin_status_authority_unavailable",
            ) from exc

        reg_pair = (str(reg_version), str(resolved_checksum))
        widget_type = str(widget.get("widget_type") or widget.get("widgetType") or "").strip()
        reg_entry = reg_entries.get(widget_type) if isinstance(reg_entries, dict) else None
        reg_plugin = reg_entry.get("plugin") if isinstance(reg_entry, dict) else None
        reg_release = approved_plugin_release(reg_plugin, pver) if isinstance(reg_plugin, dict) else None
        if (
            not isinstance(reg_entry, dict)
            or reg_entry.get("renderer") != "plugin"
            or not isinstance(reg_plugin, dict)
            or reg_plugin.get("plugin_id") != pid
            or reg_release is None
            or reg_release.get("artifact_digest") != digest
            or reg_release.get("host_api_version") != host_api
        ):
            return _make_out(
                plugin_id=pid,
                plugin_version=pver,
                artifact_digest=digest,
                host_api_version=host_api,
                decision="blocked_incompatible",
                reason_code="REGISTRY_MISMATCH",
                release_rec=release_rec,
                reg_pair=reg_pair,
            )

        # Exact host API compatibility (no same-major wildcarding).
        if host_api != self._supported_host_api_version:
            return _make_out(
                plugin_id=pid,
                plugin_version=pver,
                artifact_digest=digest,
                host_api_version=host_api,
                decision="blocked_incompatible",
                reason_code="HOST_API_UNSUPPORTED",
                release_rec=release_rec,
                reg_pair=reg_pair,
            )

        # Canonical release-state authority must exist and match exact immutable pins.
        if release_rec is None:
            return _make_out(
                plugin_id=pid,
                plugin_version=pver,
                artifact_digest=digest,
                host_api_version=host_api,
                decision="unavailable",
                reason_code="ARTIFACT_UNAVAILABLE",
                reg_pair=reg_pair,
            )

        if (
            release_rec.get("artifact_digest") != digest
            or release_rec.get("host_api_version") != host_api
            or release_rec.get("registry_version") != reg_pair[0]
            or release_rec.get("registry_checksum") != reg_pair[1]
            or release_rec.get("widget_type") != widget_type
        ):
            return _make_out(
                plugin_id=pid,
                plugin_version=pver,
                artifact_digest=digest,
                host_api_version=host_api,
                decision="blocked_incompatible",
                reason_code="REGISTRY_MISMATCH",
                release_rec=release_rec,
                reg_pair=reg_pair,
            )

        state = str(release_rec.get("state") or "")
        if state == "active":
            return _make_out(
                plugin_id=pid,
                plugin_version=pver,
                artifact_digest=digest,
                host_api_version=host_api,
                decision="allow",
                reason_code=None,
                release_rec=release_rec,
                reg_pair=reg_pair,
            )
        if state == "deprecated":
            return _make_out(
                plugin_id=pid,
                plugin_version=pver,
                artifact_digest=digest,
                host_api_version=host_api,
                decision="allow_deprecated",
                reason_code="DEPRECATED_RELEASE",
                release_rec=release_rec,
                reg_pair=reg_pair,
            )
        # "reviewed" (not activated) or any unrecognized state fails closed.
        return _make_out(
            plugin_id=pid,
            plugin_version=pver,
            artifact_digest=digest,
            host_api_version=host_api,
            decision="unavailable",
            reason_code="ARTIFACT_UNAVAILABLE",
            release_rec=release_rec,
            reg_pair=reg_pair,
        )


# ── Input validation helpers ────────────────────────────────────────────────

def _validate_post_payload(raw_body: bytes) -> Dict[str, Any]:
    if len(raw_body) > MAX_STATUS_REQUEST_BYTES:
        raise WidgetRuntimeStatusError(
            413,
            ErrorCode.REQUEST_TOO_LARGE,
            f"Widget runtime status request exceeds {MAX_STATUS_REQUEST_BYTES} bytes",
            "plugin_status_request_too_large",
        )
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WidgetRuntimeStatusError(
            422,
            ErrorCode.VALIDATION_FAILED,
            "Widget runtime status request must be valid UTF-8 JSON",
            "plugin_status_invalid_request",
        ) from exc
    if not isinstance(payload, dict):
        raise WidgetRuntimeStatusError(
            422,
            ErrorCode.VALIDATION_FAILED,
            "Widget runtime status request must be a JSON object",
            "plugin_status_invalid_request",
        )
    errors = sorted(_request_validator().iter_errors(payload), key=lambda e: list(map(str, e.absolute_path)))
    if errors:
        first = errors[0]
        path = ".".join(str(p) for p in first.absolute_path) or "request"
        raise WidgetRuntimeStatusError(
            422,
            ErrorCode.VALIDATION_FAILED,
            f"Invalid widget runtime status request ({path}): {first.message[:200]}",
            "plugin_status_invalid_request",
        )

    ctx = payload["context"]
    if (
        len(ctx["id"].encode("utf-8")) > 128
        or len(ctx["revision"].encode("utf-8")) > 256
        or ctx["kind"] not in _POST_CONTEXT_KINDS
    ):
        raise WidgetRuntimeStatusError(
            422,
            ErrorCode.VALIDATION_FAILED,
            "Invalid context identifier or revision length",
            "plugin_status_invalid_request",
        )
    for wid in payload["widget_ids"]:
        if len(wid.encode("utf-8")) > 128:
            raise WidgetRuntimeStatusError(
                422,
                ErrorCode.VALIDATION_FAILED,
                "widget_ids entries must be at most 128 UTF-8 bytes",
                "plugin_status_invalid_request",
            )
    return payload


def _parse_get_widget_ids(raw_values: Optional[List[str]]) -> Optional[List[str]]:
    if raw_values is None:
        return None
    parsed: List[str] = []
    seen: Set[str] = set()
    for item in raw_values:
        for part in str(item).split(","):
            wid = part.strip()
            if not wid:
                raise WidgetRuntimeStatusError(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    "widget_ids cannot contain empty entries",
                    "plugin_status_invalid_request",
                )
            if len(wid.encode("utf-8")) > 128:
                raise WidgetRuntimeStatusError(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    "widget_ids entries must be at most 128 UTF-8 bytes",
                    "plugin_status_invalid_request",
                )
            if wid in seen:
                raise WidgetRuntimeStatusError(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    f"Duplicate widget_id in query: {wid!r}",
                    "plugin_status_invalid_request",
                )
            seen.add(wid)
            parsed.append(wid)
    if not parsed or len(parsed) > MAX_WIDGET_IDS:
        raise WidgetRuntimeStatusError(
            422,
            ErrorCode.VALIDATION_FAILED,
            f"widget_ids must contain between 1 and {MAX_WIDGET_IDS} unique widget IDs",
            "plugin_status_invalid_request",
        )
    return parsed


# ── FastAPI router factory ──────────────────────────────────────────────────

def create_widget_runtime_status_router(
    *,
    extract_identity: Callable[..., Any],
    require_read_role: Callable[..., None],
    bff_error: Callable[..., HTTPException],
    utc_now: Callable[[], str],
    trading_room_store: Optional[Any],
    plugin_record_store: Optional[PluginRuntimeRecordStore],
    registry_pin_resolver: Optional[Callable[[Any, Any], Tuple[Dict[str, Any], str]]] = None,
    rate_limiter: Optional[PluginStatusRateLimiter] = None,
    supported_host_api_version: str = CURRENT_PLUGIN_HOST_API_VERSION,
    lease_seconds: int = PLUGIN_STATUS_LEASE_SECONDS,
    execution_deadline_seconds: float = STATUS_EXECUTION_DEADLINE_SECONDS,
    library_repository: Optional[LibraryRepository] = None,
    uow_factory: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    """Create the thin FastAPI router for ``/bff/agora/widget-runtime/status``."""
    service = WidgetRuntimeStatusService(
        trading_room_store=trading_room_store,
        plugin_record_store=plugin_record_store,
        utc_now=utc_now,
        registry_pin_resolver=registry_pin_resolver,
        rate_limiter=rate_limiter,
        supported_host_api_version=supported_host_api_version,
        lease_seconds=lease_seconds,
        execution_deadline_seconds=execution_deadline_seconds,
        library_repository=library_repository,
        uow_factory=uow_factory,
    )
    router = APIRouter(tags=["agora-widget-runtime"])

    def _raise_status_error(exc: WidgetRuntimeStatusError) -> None:
        http_exc = bff_error(
            exc.status_code,
            exc.code,
            exc.message,
            exc.reason,
            precondition_failed=exc.precondition_failed,
            suggestion=exc.suggestion,
            details_extra=exc.details_extra or None,
        )
        if exc.headers:
            http_exc.headers = {**(http_exc.headers or {}), **exc.headers}
        raise http_exc

    def _authenticate(
        authorization: Optional[str],
        x_tenant_id: Optional[str],
        x_pantheon_tenant: Optional[str],
    ):
        identity = extract_identity(authorization)
        require_read_role(identity)
        try:
            scope = resolve_agora_user_scope(
                identity,
                utc_now=utc_now,
                requested_tenant_id=x_tenant_id or x_pantheon_tenant,
            )
        except AgoraScopeResolutionError as exc:
            code = ErrorCode.AUTH_REQUIRED if exc.status_code == 401 else ErrorCode.FORBIDDEN
            raise bff_error(
                exc.status_code,
                code,
                exc.message,
                exc.reason,
                precondition_failed="agora_user_scope",
                details_extra=exc.details,
            ) from exc
        roles, groups = _identity_roles_and_groups(identity)
        return scope, roles, groups

    @router.post("/bff/agora/widget-runtime/status")
    async def post_widget_runtime_status(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
        x_pantheon_tenant: Optional[str] = Header(default=None, alias="X-Pantheon-Tenant"),
    ) -> Dict[str, Any]:
        """Typed read operation `widget_runtime.status.query` (SD_FREEZE_PLUGIN_RUNTIME §5.2)."""
        scope, roles, groups = _authenticate(authorization, x_tenant_id, x_pantheon_tenant)
        raw_body = await request.body()
        try:
            payload = _validate_post_payload(raw_body)
            ctx = payload["context"]
            data, etag = await asyncio.wait_for(
                asyncio.to_thread(
                    service.evaluate,
                    tenant_id=scope.tenant_id,
                    user_id=scope.user_id,
                    scope_id=scope.scope_id,
                    roles=roles,
                    groups=groups,
                    context_kind=ctx["kind"],
                    context_id=ctx["id"],
                    context_revision=ctx["revision"],
                    widget_ids=payload["widget_ids"],
                    known_status_revision=payload.get("known_status_revision"),
                    include_extended_details=False,
                ),
                timeout=service._execution_deadline_seconds,
            )
        except asyncio.TimeoutError:
            _raise_status_error(
                WidgetRuntimeStatusError(
                    503,
                    ErrorCode.DEPENDENCY_UNAVAILABLE,
                    "Widget runtime status read exceeded execution deadline",
                    "plugin_status_authority_unavailable",
                    precondition_failed="execution_deadline",
                )
            )
        except WidgetRuntimeStatusError as exc:
            _raise_status_error(exc)

        response.headers["ETag"] = etag
        response.headers["Cache-Control"] = "private, no-store"
        return {
            "data": data,
            "meta": {
                "snapshot_at": data["checked_at"],
                "issued_at": data["checked_at"],
                "lease_seconds": service._lease_seconds,
                "capability": "agora.widget_runtime.status.v1",
                "audience": f"tenant:{scope.tenant_id}:user:{scope.user_id}",
            },
        }

    @router.get("/bff/agora/widget-runtime/status")
    def get_widget_runtime_status(
        response: Response,
        context_kind: Optional[str] = Query(default=None),
        context_id: Optional[str] = Query(default=None),
        context_revision: Optional[str] = Query(default=None),
        widget_ids: Optional[List[str]] = Query(default=None),
        known_status_revision: Optional[str] = Query(default=None),
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
        x_pantheon_tenant: Optional[str] = Header(default=None, alias="X-Pantheon-Tenant"),
    ) -> Dict[str, Any]:
        """Context-authorized GET status query returning manifest identity, registry release, revocation, and 120s lease."""
        scope, roles, groups = _authenticate(authorization, x_tenant_id, x_pantheon_tenant)
        try:
            if not context_kind or context_kind not in _GET_CONTEXT_KINDS:
                raise WidgetRuntimeStatusError(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    "context_kind must be one of workspace|workspace_proposal|widget_revision_proposal|library_release",
                    "plugin_status_invalid_request",
                )
            if not context_id or not context_id.strip() or len(context_id.strip().encode("utf-8")) > 128:
                raise WidgetRuntimeStatusError(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    "context_id is required and must be 1..128 UTF-8 bytes",
                    "plugin_status_invalid_request",
                )
            if (
                not context_revision
                or not context_revision.strip()
                or len(context_revision.strip().encode("utf-8")) > 256
            ):
                raise WidgetRuntimeStatusError(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    "context_revision is required and must be 1..256 UTF-8 bytes",
                    "plugin_status_invalid_request",
                )
            if known_status_revision is not None and not _SHA256_PREFIXED_RE.fullmatch(known_status_revision):
                raise WidgetRuntimeStatusError(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    "known_status_revision must match ^sha256:[a-f0-9]{64}$",
                    "plugin_status_invalid_request",
                )
            parsed_widget_ids = _parse_get_widget_ids(widget_ids)
            data, etag = service.evaluate(
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
                scope_id=scope.scope_id,
                roles=roles,
                groups=groups,
                context_kind=context_kind,
                context_id=context_id.strip(),
                context_revision=context_revision.strip(),
                widget_ids=parsed_widget_ids,
                known_status_revision=known_status_revision,
                include_extended_details=True,
            )
        except WidgetRuntimeStatusError as exc:
            _raise_status_error(exc)

        response.headers["ETag"] = etag
        response.headers["Cache-Control"] = "private, no-store"
        return {
            "data": data,
            "meta": {
                "snapshot_at": data["checked_at"],
                "issued_at": data["issued_at"],
                "lease_seconds": data["lease_seconds"],
                "capability": "agora.widget_runtime.status.v1",
                "audience": f"tenant:{scope.tenant_id}:user:{scope.user_id}",
            },
        }

    router.widget_runtime_status_service = service  # type: ignore[attr-defined]
    return router
