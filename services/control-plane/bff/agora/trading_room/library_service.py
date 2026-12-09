"""Agora Library application service (WP-8A, SD_FREEZE_LIBRARY_PERSISTENCE §§2-4).

Private / shared / tenant-published widget and workspace-template Library with
immutable release pins, sanitized export/import, recipient-bound installs and
unlist / revoke / tombstone semantics.  Commercial features are deferred by
design (doc 06 §13): the data model carries no monetization fields.

All mutations run through ``store.library_commit`` /
``store.commit_library_workspace_operation`` so quota, audit, search projection,
installation pin, workspace CAS and idempotency receipt commit atomically.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from . import library_budgets as B
from .library_models import (
    AtomicCommitResult,
    IdempotencyContext,
    IdempotencyPayloadMismatchError,
    LibraryError,
    WorkspaceCasConflictError,
    canonical_json,
    conflict,
    json_bytes,
    not_found,
    quota_error,
    request_sha256,
    sha256_hex,
    validation,
)
from .library_entitlement import claimed_data_sources
from ..identity.scope import AGORA_SECURITY_REVOKE_PERMISSION, agora_permissions_for_identity
from .library_store import LibraryOpResult, _iso, _norm, _parse
from .routes.common import (
    _DEFAULT_PROPOSAL_REGISTRY_VERSION,
    _SENSITIVITY_RANK,
    _FORBIDDEN_INTERACTIONS,
    _find_view,
    _load_pinned_widget_registry,
    _touch_workspace,
    _validate_view,
    _validate_widget,
    _workspace_etag,
    _workspace_scope,
)

PACKAGE_SCHEMA = "agora.library.package.v1"
WIDGET_SCHEMA_ID = "https://pantheon/agora/widget_spec/v2"
TEMPLATE_SCHEMA_ID = "https://pantheon/agora/dashboard_recipe/v2"
SEMVER = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
PERM_RANK = {"view": 1, "install": 2, "export": 3}
ASSET_KINDS = ("widget", "workspace_template")
VISIBILITIES = ("shared", "tenant_published")
UNPINNED_TOKENS = ("latest", "*", "^", "~", ">", "<", "||")

_FORBIDDEN_KEYS = {
    "rows", "data", "records", "series_data",
    "authorization", "api_key", "apikey", "secret", "token", "cookie", "password", "dsn",
    "account_id", "broker_id", "client_account",
    "tenant_id", "user_id",
}
_FORBIDDEN_SUBSTRINGS = (
    "http://", "https://", "ws://", "wss://", "/bff/", "openclaw", "mcp://",
    "pantheon-worker", "services.", "<script", "javascript:", "data:text/html",
    "onerror=", "onload=", "eval(", "new function",
)
_PACKAGE_KEYS = {
    "package_schema", "asset_kind", "title", "description", "categories", "tags",
    "canonical_schema_id", "payload", "content_sha256", "dependency_lock",
    "parameter_slots", "sensitivity", "can_export", "origin_release_id", "package_sha256",
}


def _iso_after(now: str, seconds: int) -> str:
    return _iso(_parse(now) + timedelta(seconds=seconds))


def _short(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------------------
# Sanitization scanner (shared by publish-preview, export and import)
# ---------------------------------------------------------------------------


def scan_forbidden(node: Any, path: str = "$") -> List[str]:
    """Return JSON paths holding forbidden content (never mutates)."""
    hits: List[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            child = f"{path}.{key}"
            if _forbidden_key(key, value) or _forbidden_string(value):
                hits.append(child)
                continue
            hits.extend(scan_forbidden(value, child))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            child = f"{path}[{index}]"
            if _forbidden_string(value):
                hits.append(child)
                continue
            hits.extend(scan_forbidden(value, child))
    elif _forbidden_string(node):
        hits.append(path)
    return hits


def _forbidden_key(key: Any, value: Any) -> bool:
    lowered = str(key).lower()
    if lowered not in _FORBIDDEN_KEYS:
        return False
    if lowered in {"rows", "data", "records", "series_data"}:
        return isinstance(value, (list, dict))
    return True


def _forbidden_string(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    lowered = value.lower()
    return value in _FORBIDDEN_INTERACTIONS or any(tok in lowered for tok in _FORBIDDEN_SUBSTRINGS)


def redact(node: Any, path: str = "$") -> Tuple[Any, List[str]]:
    """Strip forbidden keys/strings; returns (sanitized copy, redacted paths)."""
    redacted: List[str] = []
    if isinstance(node, dict):
        out: Dict[str, Any] = {}
        for key, value in node.items():
            child = f"{path}.{key}"
            if _forbidden_key(key, value) or _forbidden_string(value):
                redacted.append(child)
                continue
            sub, sub_red = redact(value, child)
            out[key] = sub
            redacted.extend(sub_red)
        return out, redacted
    if isinstance(node, list):
        items: List[Any] = []
        for index, value in enumerate(node):
            child = f"{path}[{index}]"
            if _forbidden_string(value):
                redacted.append(child)
                continue
            sub, sub_red = redact(value, child)
            items.append(sub)
            redacted.extend(sub_red)
        return items, redacted
    return node, redacted


def _walk_text(node: Any) -> Iterable[str]:
    if isinstance(node, dict):
        for k, v in node.items():
            yield str(k)
            yield from _walk_text(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_text(v)
    elif isinstance(node, str):
        yield node


def _has_unpinned(value: str) -> bool:
    return any(tok in value for tok in UNPINNED_TOKENS) or not value.strip()


class LibraryService:
    def __init__(
        self,
        trading_room_service: Any,
        *,
        entitlement_fn: Optional[Callable[[str, str], Optional[Set[str]]]] = None,
    ) -> None:
        self.trs = trading_room_service
        self.store = trading_room_service.store
        # entitlement_fn(tenant_id, user_id) -> allowed data-source ids, or None for "no allowlist wired".
        self.entitlement_fn = entitlement_fn

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------

    def _now(self) -> str:
        return _norm(self.trs.utc_now())

    def _caller(self, identity: Any) -> Dict[str, Any]:
        scope = _workspace_scope(identity)
        groups = identity.get("groups") if isinstance(identity, dict) else getattr(identity, "groups", None)
        return {
            "tenant_id": scope["tenant_id"],
            "user_id": scope["user_id"],
            "roles": set(self.trs._identity_roles(identity)),
            "groups": {str(g) for g in (groups or [])},
            "permissions": set(agora_permissions_for_identity(identity)),
            "claimed_sources": set(claimed_data_sources(identity)),
        }

    @staticmethod
    def _is_admin(caller: Dict[str, Any]) -> bool:
        # tenant administrator / security operator == holder of the centrally mapped revoke permission
        return AGORA_SECURITY_REVOKE_PERMISSION in caller["permissions"]

    def _idem(
        self, key: Optional[str], *, op: str, resource: str, method: str, path: str,
        if_match: Optional[str], body: Any,
    ) -> Optional[IdempotencyContext]:
        if not key:
            return None
        if not (1 <= len(key) <= 128) or not all(32 < ord(c) < 127 for c in key):
            raise validation("library_idempotency_key_invalid", "Idempotency-Key must be 1..128 printable ASCII")
        return IdempotencyContext(op, resource, key, request_sha256(method=method, path=path, if_match=if_match, body=body))

    def _require_if_match(self, if_match: Optional[str], etag: str, *, mismatch: str = "library_asset_etag_mismatch") -> None:
        supplied = str(if_match or "").strip()
        if not supplied:
            raise LibraryError(428, "PRECONDITION_FAILED", "missing_if_match", "If-Match header is required",
                               details={"current_etag": etag})
        if supplied == "*" or supplied != etag:
            raise LibraryError(412, "PRECONDITION_FAILED", mismatch, "Library resource changed after the client snapshot",
                               retryable=True, details={"current_etag": etag})

    def _commit(
        self, caller: Dict[str, Any], *, op: str, op_type: str, idem: Optional[IdempotencyContext],
        fn: Callable[[Any], LibraryOpResult], payload_write: bool = False, metadata_bytes: int = 0,
        correlation_id: Optional[str] = None, workspace_scope: bool = False,
    ) -> AtomicCommitResult:
        try:
            return self.store.library_commit(
                tenant_id=caller["tenant_id"], user_id=caller["user_id"], operation_id=op,
                operation_type=op_type, now=self._now(), correlation_id=correlation_id or _short("corr"),
                idempotency=idem, fn=fn, payload_write=payload_write, metadata_bytes=metadata_bytes,
                workspace_scope=workspace_scope,
            )
        except IdempotencyPayloadMismatchError as exc:
            raise LibraryError(
                409, "IDEMPOTENCY_CONFLICT", "idempotency_payload_mismatch",
                "Idempotency-Key was already used with a different request",
                details={"operation_id": exc.operation_id},
            )

    # ------------------------------------------------------------------
    # views / projections
    # ------------------------------------------------------------------

    @staticmethod
    def _asset_etag(asset: Dict[str, Any]) -> str:
        digest = sha256_hex({k: asset[k] for k in sorted(asset) if k not in {"etag"}})[:8]
        return f'"lib-asset:{asset["asset_id"]}:v{asset["etag_rev"]}:{digest}"'

    def _asset_view(self, asset: Dict[str, Any], tx: Any, caller: Dict[str, Any], *, owner_view: bool) -> Dict[str, Any]:
        view = {
            "assetId": asset["asset_id"], "assetKind": asset["asset_kind"], "visibility": asset["visibility"],
            "status": asset["status"], "title": asset["title"], "description": asset["description"],
            "categories": list(asset["categories"]), "tags": list(asset["tags"]),
            "latestReleaseId": asset.get("latest_release_id"), "latestReleaseNumber": asset["latest_release_number"],
            "sensitivity": asset["sensitivity"], "canExport": asset["can_export"], "originType": asset["origin_type"],
            "originRef": asset.get("origin_ref"), "attributionVerified": asset["attribution_verified"],
            "publisherUserId": asset["owner_user_id"], "createdAt": asset["created_at"], "updatedAt": asset["updated_at"],
            "etag": asset["etag"],
        }
        if owner_view:
            view["currentDraftRevisionId"] = asset.get("current_draft_revision_id")
            if asset.get("import_report"):
                view["importReport"] = copy.deepcopy(asset["import_report"])
        releases = [
            self._release_view(r) for r in sorted(tx.releases.values(), key=lambda r: r["release_number"])
            if r["asset_id"] == asset["asset_id"] and self._release_readable(tx, r, caller)
        ]
        view["releases"] = releases
        return view

    @staticmethod
    def _release_view(rel: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "releaseId": rel["release_id"], "assetId": rel["asset_id"], "releaseNumber": rel["release_number"],
            "releaseVersion": rel["release_version"], "compatibilityClass": rel["compatibility_class"],
            "publicationState": rel["publication_state"], "visibility": rel["visibility"],
            "listingTitle": rel["listing_title"], "listingSummary": rel["listing_summary"],
            "categories": list(rel["categories"]), "tags": list(rel["tags"]),
            "contentSha256": rel["content_sha256"], "dependencyLock": copy.deepcopy(rel["dependency_lock"]),
            "replacementReleaseId": rel.get("replacement_release_id"), "deprecationReason": rel.get("deprecation_reason"),
            "revocationReason": rel.get("revocation_reason"), "publisherUserId": rel["publisher_user_id"],
            "publishedAt": rel["published_at"], "updatedAt": rel["updated_at"],
        }

    @staticmethod
    def _installation_view(ins: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "installationId": ins["installation_id"], "assetId": ins["asset_id"], "releaseId": ins["release_id"],
            "assetKind": ins["asset_kind"], "workspaceId": ins["workspace_id"],
            "workspaceVersionId": ins["workspace_version_id"], "pinnedReleaseNumber": ins["pinned_release_number"],
            "pinnedReleaseVersion": ins["pinned_release_version"], "dependencyLock": copy.deepcopy(ins["dependency_lock"]),
            "recipientBindings": copy.deepcopy(ins["recipient_bindings"]), "installedViewIds": list(ins["installed_view_ids"]),
            "installedWidgetIds": list(ins["installed_widget_ids"]), "status": ins["status"],
            "previousInstallationId": ins.get("previous_installation_id"), "sourceProposalId": ins["source_proposal_id"],
            "installedAt": ins["installed_at"], "updatedAt": ins["updated_at"],
        }

    # ------------------------------------------------------------------
    # access predicates (SD freeze §2.3)
    # ------------------------------------------------------------------

    def _grant_rank(self, tx: Any, asset_id: str, caller: Dict[str, Any]) -> int:
        best = 0
        principals = {("user", caller["user_id"])} | {("role", r) for r in caller["roles"]} | {("group", g) for g in caller["groups"]}
        for grant in tx.grants.values():
            if grant["asset_id"] != asset_id or grant.get("revoked_at") or grant["tenant_id"] != caller["tenant_id"]:
                continue
            if (grant["principal_type"], grant["principal_id"]) in principals:
                best = max(best, PERM_RANK[grant["permission"]])
        return best

    def _asset_owner(self, asset: Dict[str, Any], caller: Dict[str, Any]) -> bool:
        return asset["tenant_id"] == caller["tenant_id"] and asset["owner_user_id"] == caller["user_id"]

    def _release_readable(self, tx: Any, rel: Dict[str, Any], caller: Dict[str, Any]) -> bool:
        if rel["tenant_id"] != caller["tenant_id"]:
            return False
        if rel["publisher_user_id"] == caller["user_id"]:
            return True
        if rel["publication_state"] not in ("published", "deprecated"):
            return False
        if rel["visibility"] == "tenant_published":
            return True
        return self._grant_rank(tx, rel["asset_id"], caller) >= 1

    def _release_permission(self, tx: Any, rel: Dict[str, Any], caller: Dict[str, Any]) -> int:
        if rel["publisher_user_id"] == caller["user_id"] and rel["tenant_id"] == caller["tenant_id"]:
            return 3
        if rel["visibility"] == "tenant_published" and rel["tenant_id"] == caller["tenant_id"]:
            rank = 2  # tenant_published implies view + install
            asset = tx.assets.get(rel["asset_id"])
            if asset and asset.get("can_export"):
                rank = max(rank, 3)
            return max(rank, self._grant_rank(tx, rel["asset_id"], caller))
        return self._grant_rank(tx, rel["asset_id"], caller)

    def _asset_readable(self, tx: Any, asset: Dict[str, Any], caller: Dict[str, Any]) -> bool:
        if asset["tenant_id"] != caller["tenant_id"]:
            return False
        if self._asset_owner(asset, caller):
            return asset["status"] != "deleted_tombstone"
        if asset["status"] == "deleted_tombstone":
            return False
        return any(
            r["asset_id"] == asset["asset_id"] and self._release_readable(tx, r, caller)
            for r in tx.releases.values()
        )

    def _load_asset(self, tx: Any, asset_id: str, caller: Dict[str, Any], *, owner_only: bool = False) -> Dict[str, Any]:
        asset = tx.assets.get(asset_id)
        if asset is None or not self._asset_readable(tx, asset, caller):
            raise not_found("library asset")
        if owner_only and not self._asset_owner(asset, caller):
            raise LibraryError(403, "FORBIDDEN", "library_owner_required", "Only the asset owner may do this")
        return asset

    def _load_release(self, tx: Any, release_id: str, caller: Dict[str, Any]) -> Dict[str, Any]:
        rel = tx.releases.get(release_id)
        if rel is None or not self._release_readable(tx, rel, caller):
            raise not_found("library release")
        return rel

    # ------------------------------------------------------------------
    # validation of canonical payloads
    # ------------------------------------------------------------------

    def _registry(self, version: Optional[str] = None) -> Tuple[Dict[str, Any], str, str]:
        version = version or _DEFAULT_PROPOSAL_REGISTRY_VERSION
        entries, checksum = _load_pinned_widget_registry(version)
        return entries, checksum, version

    def _validate_payload(
        self, kind: str, payload: Any, *, declared_sensitivity: Optional[str] = None
    ) -> Tuple[str, Dict[str, Any], List[Dict[str, Any]]]:
        """Validate payload; returns (min sensitivity, slots, widgets)."""
        if not isinstance(payload, dict):
            raise validation("library_import_schema_invalid", "payload must be an object")
        now = self._now()
        entries, _checksum, version = self._registry()
        widgets: List[Dict[str, Any]] = []
        slots: List[Dict[str, Any]] = []
        errors: List[str] = []
        if kind == "widget":
            widgets = [payload]
            errors.extend(_validate_widget(payload, now=now, path="payload", registry_version=version))
        else:
            views = payload.get("views")
            if not isinstance(views, list) or not views:
                raise validation("library_import_schema_invalid", "workspace_template payload requires non-empty views")
            extra = set(payload) - {"views", "parameter_slots"}
            if extra:
                raise validation("library_import_schema_invalid", f"unsupported template fields {sorted(extra)}")
            slots = payload.get("parameter_slots") or []
            if not isinstance(slots, list):
                raise validation("library_import_schema_invalid", "parameter_slots must be an array")
            for index, view in enumerate(views):
                errors.extend(_validate_view(view, now=now, path=f"payload.views[{index}]"))
                widgets.extend(w for w in (view.get("widgets") or []) if isinstance(w, dict))
        for widget in widgets:
            if json_bytes(widget) > B.LIBRARY_MAX_WIDGET_CONFIG_BYTES:
                raise LibraryError(413, "REQUEST_TOO_LARGE", "library_package_too_large",
                                   "A widget configuration exceeds 128 KiB")
        if errors:
            raise validation("library_schema_or_registry_incompatible", "; ".join(errors[:5]), errors=errors[:20])
        minimum = "public_market"
        for widget in widgets:
            entry = entries.get(str(widget.get("widgetType") or "")) or {}
            for candidate in (str(entry.get("sensitivity") or ""), str(widget.get("sensitivity") or "")):
                if _SENSITIVITY_RANK.get(candidate, -1) > _SENSITIVITY_RANK[minimum]:
                    minimum = candidate
        if declared_sensitivity is not None and _SENSITIVITY_RANK.get(declared_sensitivity, -1) < _SENSITIVITY_RANK[minimum]:
            raise validation("library_sensitivity_downgraded", "Sensitivity cannot be lowered below the registry minimum",
                             minimum=minimum)
        return minimum, {"slots": slots}, widgets

    def _build_lock(self, kind: str, payload: Dict[str, Any], widgets: List[Dict[str, Any]], *, revision_id: str, content_sha: str) -> Dict[str, Any]:
        entries, checksum, version = self._registry()
        lock = {
            "lock_schema_version": "1.0",
            "registry": {"registry_version": version, "registry_checksum": checksum},
            "widget_definitions": [
                {
                    "widget_type": w.get("widgetType"),
                    "renderer_mode": (entries.get(str(w.get("widgetType"))) or {}).get("renderer", "chart_spec"),
                    "chart_spec_version": str((w.get("chartSpec") or {}).get("version") or "1.0"),
                }
                for w in widgets
            ],
            "content": {
                "canonical_schema_id": WIDGET_SCHEMA_ID if kind == "widget" else TEMPLATE_SCHEMA_ID,
                "revision_id": revision_id,
                "content_sha256": content_sha,
            },
            "plugins": self._plugin_pins(widgets, entries),
            "vega_runtime": self._vega_runtime(widgets),
            "factor_rules": self._factor_rule_pins(widgets),
            "data_requirements": [
                {"data_source_id": str(w.get("dataSource") or ""), "required_fields": [],
                 "query_param_schema_digest": sha256_hex(w.get("query") or {}),
                 "dataset_version": None, "dataset_digest": None}
                for w in widgets
            ],
            "constituent_widgets": [
                {"widget_slot_id": str(w.get("id") or ""), "source_release_id": None, "content_sha256": sha256_hex(w)}
                for w in widgets
            ],
        }
        self._assert_pinned(lock)
        return lock

    @staticmethod
    def _pick(node: Any, *names: str) -> Any:
        if isinstance(node, dict):
            for n in names:
                if node.get(n) not in (None, ""):
                    return node[n]
        return None

    def _plugin_pins(self, widgets: List[Dict[str, Any]], entries: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Exact plugin pins from the widget's declared plugin, falling back to the registry release descriptor."""
        pins: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for w in widgets:
            wtype = str(w.get("widgetType") or "")
            declared = w.get("plugin") if isinstance(w.get("plugin"), dict) else None
            desc = (entries.get(wtype) or {}).get("plugin")
            src = declared or (desc if isinstance(desc, dict) else None)
            if not src:
                continue
            pin = {"widget_type": wtype, **{k: str(src.get(k) or "") for k in
                   ("plugin_id", "plugin_version", "artifact_digest", "host_api_version")}}
            if not all(pin[k] for k in ("plugin_id", "plugin_version", "artifact_digest", "host_api_version")):
                raise validation("library_unpinned_dependency_rejected", "Plugin pin is incomplete")
            pins[(wtype, pin["plugin_id"])] = pin
        return [pins[k] for k in sorted(pins)]

    def _vega_runtime(self, widgets: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Vega runtime pin required (and exact) whenever any widget uses the vega_lite adapter."""
        merged: Dict[str, str] = {}
        needs = False
        for w in widgets:
            adapter = self._pick(w, "renderer_adapter", "rendererAdapter") or self._pick(w.get("chartSpec"), "adapter")
            pins = self._pick(w, "dependency_pins", "dependencyPins") or {}
            vega = pins.get("vega") if isinstance(pins, dict) else None
            if adapter != "vega_lite" and not vega:
                continue
            needs = True
            if not isinstance(vega, dict) or not all(vega.get(k) for k in ("vega_lite", "vega", "vega_interpreter")):
                raise validation("library_unpinned_dependency_rejected", "vega_lite widget requires exact vega pins")
            for k in ("vega_lite", "vega", "vega_interpreter"):
                if merged.setdefault(k, str(vega[k])) != str(vega[k]):
                    raise validation("library_unpinned_dependency_rejected", "Widgets pin conflicting Vega runtimes")
        if not needs:
            return None
        return {
            "chart_spec_version": "2.1",
            "adapter_contract_version": merged["vega_interpreter"],
            "release_build_manifest_ref": f"vega-lite@{merged['vega_lite']}+vega@{merged['vega']}",
        }

    def _factor_rule_pins(self, widgets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Factor-rule pins from FactorSeriesQueryV2-style widget queries (rule digest is the exact identity)."""
        rules: Dict[str, Dict[str, Any]] = {}
        for w in widgets:
            q = w.get("query")
            ref = self._pick(q, "rule_ref")
            if not ref:
                continue
            digest = str(self._pick(q, "rule_digest") or "")
            if not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise validation("library_unpinned_dependency_rejected", "Factor rule requires a 64-hex rule_digest")
            rules[str(ref)] = {
                "rule_ref": str(ref),
                "rule_version": str(self._pick(q, "rule_version") or digest),
                "rule_digest": digest,
                "evaluator_semantics_version": str(self._pick(q, "evaluator_semantics_version") or "factor_rule_eval.v2"),
                "parameter_schema_digest": sha256_hex(self._pick(q, "parameters") or {}),
            }
        return [rules[k] for k in sorted(rules)]

    @staticmethod
    def _assert_pinned(lock: Dict[str, Any]) -> None:
        candidates = [str((lock.get("registry") or {}).get("registry_version") or "")]
        for plugin in lock.get("plugins") or []:
            candidates += [str(plugin.get("plugin_version") or ""), str(plugin.get("host_api_version") or "")]
        for rule in lock.get("factor_rules") or []:
            candidates.append(str(rule.get("rule_version") or ""))
        for value in candidates:
            if _has_unpinned(value):
                raise validation("library_unpinned_dependency_rejected", "Dependencies must be exact immutable versions")

    # ------------------------------------------------------------------
    # search projection (synchronous, <= 2 KiB per row, zero per-recipient duplication)
    # ------------------------------------------------------------------

    def _reindex_asset(self, tx: Any, asset: Dict[str, Any], now: str) -> None:
        for key in [k for k in tx.search_rows if k == f"priv:{asset['asset_id']}"]:
            del tx.search_rows[key]
        if asset["status"] != "deleted_tombstone":
            tx.search_rows[f"priv:{asset['asset_id']}"] = self._search_row(
                key=f"priv:{asset['asset_id']}", entry_kind="private_asset", asset=asset, release=None,
                owner_scope=asset["owner_user_id"], visibility="private", now=now,
            )
        for rel in tx.releases.values():
            if rel["asset_id"] != asset["asset_id"]:
                continue
            key = f"rel:{rel['release_id']}"
            if rel["publication_state"] in ("published", "deprecated"):
                tx.search_rows[key] = self._search_row(
                    key=key, entry_kind="shared_release", asset=asset, release=rel, owner_scope=None,
                    visibility=rel["visibility"], now=now,
                )
            else:
                tx.search_rows.pop(key, None)

    def _search_row(self, *, key: str, entry_kind: str, asset: Dict[str, Any], release: Optional[Dict[str, Any]],
                    owner_scope: Optional[str], visibility: str, now: str) -> Dict[str, Any]:
        title = (release or asset)["listing_title" if release else "title"]
        summary = release["listing_summary"] if release else asset["description"]
        categories = list((release or asset)["categories"])
        tags = list((release or asset)["tags"])
        lock = (release or {}).get("dependency_lock") or {}
        sources = sorted({d["data_source_id"] for d in lock.get("data_requirements", []) if d.get("data_source_id")})
        renderers = sorted({d["renderer_mode"] for d in lock.get("widget_definitions", []) if d.get("renderer_mode")})
        status = "compatible"
        if release and release["publication_state"] == "deprecated":
            status = "deprecated"
        projection = {
            "assetId": asset["asset_id"], "releaseId": (release or {}).get("release_id"), "title": title[:160],
            "summary": summary[:400], "assetKind": asset["asset_kind"], "visibility": visibility,
            "categories": categories[:8], "tags": tags[:16], "sensitivity": asset["sensitivity"],
            "compatibilityStatus": status, "releaseVersion": (release or {}).get("release_version"),
        }
        while json_bytes(projection) > B.LIBRARY_MAX_SEARCH_ROW_BYTES:
            projection["summary"] = projection["summary"][: max(0, len(projection["summary"]) // 2)]
            if not projection["summary"]:
                projection["tags"] = projection["tags"][:2]
                projection["categories"] = projection["categories"][:2]
                break
        return {
            "search_row_id": key, "tenant_id": asset["tenant_id"], "entry_kind": entry_kind,
            "owner_scope_user_id": owner_scope, "asset_id": asset["asset_id"],
            "release_id": (release or {}).get("release_id"), "visibility": visibility, "asset_kind": asset["asset_kind"],
            "renderer_modes": renderers, "required_data_sources": sources,
            "publisher_user_id": (release or asset).get("publisher_user_id") or asset["owner_user_id"],
            "categories": categories, "tags": tags, "compatibility_status": status,
            "search_text": " ".join([title, summary, *categories, *tags, asset["asset_kind"]]).lower(),
            "projection_json": projection, "updated_at": now,
        }

    def search_library(self, identity: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        caller = self._caller(identity)
        scope = str(params.get("scope") or "all")
        if scope not in ("mine", "collection", "shared", "tenant", "all"):
            raise validation("library_search_scope_invalid", "scope must be mine|collection|shared|tenant|all")
        page_size = max(1, min(int(params.get("page_size") or 20), 50))
        try:
            offset = int(base64.urlsafe_b64decode(str(params["cursor"]).encode()).decode()) if params.get("cursor") else 0
        except Exception:
            raise validation("library_cursor_invalid", "cursor is invalid")
        needle = str(params.get("q") or "").lower().split()

        def run(tx: Any) -> List[Dict[str, Any]]:
            rows = []
            for row in tx.search_rows.values():
                if row["tenant_id"] != caller["tenant_id"]:
                    continue
                if not self._row_visible(tx, row, caller):
                    continue
                if scope == "mine" and not (row["entry_kind"] == "private_asset" or row["publisher_user_id"] == caller["user_id"]):
                    continue
                if scope == "collection" and row["entry_kind"] != "collection_entry":
                    continue
                if scope == "shared" and not (row["entry_kind"] == "shared_release" and row["visibility"] == "shared"):
                    continue
                if scope == "tenant" and not (row["entry_kind"] == "shared_release" and row["visibility"] == "tenant_published"):
                    continue
                if scope == "all" and row["entry_kind"] == "collection_entry":
                    continue
                if params.get("kind") and row["asset_kind"] != params["kind"]:
                    continue
                if params.get("renderer") and params["renderer"] not in row["renderer_modes"]:
                    continue
                if params.get("data_source") and params["data_source"] not in row["required_data_sources"]:
                    continue
                if params.get("compatibility") and row["compatibility_status"] != params["compatibility"]:
                    continue
                if params.get("publisher") and row["publisher_user_id"] != params["publisher"]:
                    continue
                if params.get("category") and params["category"] not in row["categories"]:
                    continue
                if params.get("tag") and params["tag"] not in row["tags"]:
                    continue
                if any(tok not in row["search_text"] for tok in needle):
                    continue
                rows.append(row)
            rows.sort(key=lambda r: (r["updated_at"], r["search_row_id"]), reverse=True)
            return copy.deepcopy(rows)

        rows = self.store.library_read(run, tenant_id=caller["tenant_id"])
        page = rows[offset: offset + page_size]
        nxt = offset + page_size
        return {
            "items": [r["projection_json"] for r in page],
            "total": len(rows),  # counted AFTER the access predicate
            "nextCursor": base64.urlsafe_b64encode(str(nxt).encode()).decode() if nxt < len(rows) else None,
        }

    def _row_visible(self, tx: Any, row: Dict[str, Any], caller: Dict[str, Any]) -> bool:
        if row["owner_scope_user_id"] is not None:
            if row["owner_scope_user_id"] != caller["user_id"]:
                return False
            if row["entry_kind"] == "collection_entry":
                asset = tx.assets.get(row["asset_id"])
                return bool(asset and self._asset_readable(tx, asset, caller))
            return True
        if row["visibility"] == "tenant_published":
            return True
        return row["publisher_user_id"] == caller["user_id"] or self._grant_rank(tx, row["asset_id"], caller) >= 1

    # ------------------------------------------------------------------
    # assets
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_list(value: Any, *, limit: int, field: str) -> List[str]:
        if value is None:
            return []
        if not isinstance(value, list) or len(value) > limit or any(
            not isinstance(v, str) or not (1 <= len(v) <= 48) for v in value
        ):
            raise validation("library_metadata_invalid", f"{field} must be at most {limit} strings of 1..48 characters")
        return list(dict.fromkeys(value))

    def _metadata(self, body: Dict[str, Any], current: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        cur = current or {}
        title = body.get("title", cur.get("title"))
        if not isinstance(title, str) or not (1 <= len(title) <= 160):
            raise validation("library_metadata_invalid", "title must be 1..160 characters")
        description = body.get("description", cur.get("description", ""))
        if not isinstance(description, str) or len(description) > 2000:
            raise validation("library_metadata_invalid", "description must be at most 2000 characters")
        meta = {
            "title": title,
            "description": description,
            "categories": self._clean_list(body.get("categories", cur.get("categories")), limit=8, field="categories"),
            "tags": self._clean_list(body.get("tags", cur.get("tags")), limit=16, field="tags"),
        }
        if json_bytes(meta) > B.LIBRARY_MAX_ASSET_METADATA_BYTES:
            raise validation("library_metadata_invalid", "asset metadata exceeds 4 KiB")
        return meta

    def _user_asset_count(self, tx: Any, caller: Dict[str, Any]) -> int:
        return sum(
            1 for a in tx.assets.values()
            if a["tenant_id"] == caller["tenant_id"] and a["owner_user_id"] == caller["user_id"]
            and a["status"] != "deleted_tombstone"
        )

    def _new_revision(
        self, tx: Any, caller: Dict[str, Any], asset: Dict[str, Any], *, kind: str, payload: Dict[str, Any],
        revision_kind: str, sensitivity: str, slots: List[Dict[str, Any]], now: str, can_export: bool,
    ) -> Dict[str, Any]:
        revisions = [r for r in tx.revisions.values() if r["asset_id"] == asset["asset_id"]]
        number = max([r["revision_number"] for r in revisions], default=0) + 1
        payload_bytes = json_bytes(payload)
        if payload_bytes > B.LIBRARY_MAX_PORTABLE_PACKAGE_BYTES:
            raise LibraryError(413, "REQUEST_TOO_LARGE", "library_package_too_large", "Payload exceeds 256 KiB")
        retained = [r for r in revisions]
        if len(retained) >= B.LIBRARY_MAX_REVISIONS_PER_ASSET:
            tx._prune(now, tenant_id=caller["tenant_id"], user_id=caller["user_id"])
            # evict oldest unreferenced non-current revisions to stay at <= 20 retained
            referenced = tx._referenced_revision_ids()
            for rev in sorted(retained, key=lambda r: r["revision_number"]):
                if len([r for r in tx.revisions.values() if r["asset_id"] == asset["asset_id"]]) < B.LIBRARY_MAX_REVISIONS_PER_ASSET:
                    break
                if rev["revision_id"] not in referenced and tx.revisions.get(rev["revision_id"]):
                    del tx.revisions[rev["revision_id"]]
            if len([r for r in tx.revisions.values() if r["asset_id"] == asset["asset_id"]]) >= B.LIBRARY_MAX_REVISIONS_PER_ASSET:
                raise quota_error("library_quota_reached", "Revision limit (20 per asset) reached")
        tx.admit_payload_bytes(caller["tenant_id"], caller["user_id"], payload_bytes, now=now)
        rev_id = _short("librev")
        content_sha = sha256_hex(payload)
        row = {
            "revision_id": rev_id, "asset_id": asset["asset_id"], "tenant_id": caller["tenant_id"],
            "owner_user_id": caller["user_id"], "revision_number": number, "revision_kind": revision_kind,
            "canonical_schema_id": WIDGET_SCHEMA_ID if kind == "widget" else TEMPLATE_SCHEMA_ID,
            "canonical_payload": copy.deepcopy(payload), "content_sha256": content_sha, "dependency_lock": {},
            "parameter_slots": copy.deepcopy(slots), "required_sources": [], "sensitivity": sensitivity,
            "can_export": can_export, "payload_bytes": payload_bytes, "created_at": now, "prunable_after": None,
        }
        tx.revisions[rev_id] = row
        return row

    def _touch_asset(self, asset: Dict[str, Any], now: str) -> None:
        asset["updated_at"] = now
        asset["etag_rev"] = int(asset.get("etag_rev", 0)) + 1
        asset["etag"] = self._asset_etag(asset)

    def create_asset(self, body: Dict[str, Any], identity: Any, idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        kind = str(body.get("assetKind") or "")
        if kind not in ASSET_KINDS:
            raise validation("library_import_schema_invalid", "assetKind must be widget or workspace_template")
        meta = self._metadata(body)
        payload = body.get("payload")
        minimum, slotinfo, widgets = self._validate_payload(kind, payload, declared_sensitivity=body.get("sensitivity"))
        sensitivity = str(body.get("sensitivity") or minimum)
        idem = self._idem(idempotency_key, op="library.assets.create", resource=caller["user_id"], method="POST",
                          path="/bff/agora/library/assets", if_match=None, body=body)

        def fn(tx: Any) -> LibraryOpResult:
            now = self._now()
            if self._user_asset_count(tx, caller) >= B.LIBRARY_MAX_ASSETS_PER_USER:
                raise quota_error("library_quota_reached", "Saved asset limit (50 per user) reached")
            asset_id = _short("liba")
            asset = {
                "asset_id": asset_id, "tenant_id": caller["tenant_id"], "owner_user_id": caller["user_id"],
                "asset_kind": kind, "visibility": "private", "status": "draft", **meta,
                "current_draft_revision_id": None, "latest_release_id": None, "latest_release_number": 0,
                "sensitivity": sensitivity, "can_export": bool(body.get("canExport", False)), "origin_type": "authored",
                "origin_ref": body.get("originRef") if isinstance(body.get("originRef"), str) else None,
                "attribution_verified": False, "metadata_bytes": json_bytes(meta), "created_at": now, "updated_at": now,
                "deleted_at": None, "etag_rev": 1,
            }
            tx.assets[asset_id] = asset
            rev = self._new_revision(tx, caller, asset, kind=kind, payload=payload, revision_kind="private_draft",
                                     sensitivity=sensitivity, slots=slotinfo["slots"], now=now, can_export=asset["can_export"])
            asset["current_draft_revision_id"] = rev["revision_id"]
            asset["etag"] = self._asset_etag(asset)
            self._reindex_asset(tx, asset, now)
            view = self._asset_view(asset, tx, caller, owner_view=True)
            return LibraryOpResult(
                status=201, etag=asset["etag"], body={"asset": view}, ref={"assetId": asset_id},
                audit={"asset_id": asset_id, "revision_id": rev["revision_id"], "payload_bytes_delta": rev["payload_bytes"],
                       "metadata_bytes_delta": asset["metadata_bytes"], "summary": {"assetKind": kind}},
            )

        return self._commit(caller, op="library.assets.create", op_type="asset_create", idem=idem, fn=fn,
                            payload_write=True, metadata_bytes=json_bytes(meta))

    def get_asset(self, asset_id: str, identity: Any) -> Tuple[Dict[str, Any], str]:
        caller = self._caller(identity)

        def run(tx: Any) -> Dict[str, Any]:
            asset = self._load_asset(tx, asset_id, caller)
            return self._asset_view(asset, tx, caller, owner_view=self._asset_owner(asset, caller))

        view = self.store.library_read(run, tenant_id=caller["tenant_id"])
        return view, view["etag"]

    def update_asset(self, asset_id: str, body: Dict[str, Any], identity: Any, if_match: Optional[str],
                     idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        idem = self._idem(idempotency_key, op="library.assets.update", resource=asset_id, method="PATCH",
                          path=f"/bff/agora/library/assets/{asset_id}", if_match=if_match, body=body)
        has_payload = "payload" in body
        meta_keys = {"title", "description", "categories", "tags", "canExport"}
        if not (has_payload or meta_keys & set(body)):
            raise validation("library_metadata_invalid", "nothing to update")

        def fn(tx: Any) -> LibraryOpResult:
            now = self._now()
            asset = self._load_asset(tx, asset_id, caller, owner_only=True)
            self._require_if_match(if_match, asset["etag"])
            meta = self._metadata(body, asset)
            asset.update(meta)
            asset["metadata_bytes"] = json_bytes(meta)
            if "canExport" in body:
                asset["can_export"] = bool(body["canExport"])
            delta = 0
            rev_id = asset.get("current_draft_revision_id")
            if has_payload:
                minimum, slotinfo, _w = self._validate_payload(
                    asset["asset_kind"], body["payload"], declared_sensitivity=asset["sensitivity"])
                old = tx.revisions.get(asset["current_draft_revision_id"] or "")
                rev = self._new_revision(tx, caller, asset, kind=asset["asset_kind"], payload=body["payload"],
                                         revision_kind="private_draft", sensitivity=asset["sensitivity"],
                                         slots=slotinfo["slots"], now=now, can_export=asset["can_export"])
                if old is not None:
                    old["prunable_after"] = _iso(_parse(now) + timedelta(seconds=B.SUPERSEDED_REVISION_PRUNE_SECONDS))
                asset["current_draft_revision_id"] = rev["revision_id"]
                rev_id = rev["revision_id"]
                delta = rev["payload_bytes"]
            self._touch_asset(asset, now)
            self._reindex_asset(tx, asset, now)
            return LibraryOpResult(
                etag=asset["etag"], body={"asset": self._asset_view(asset, tx, caller, owner_view=True)},
                ref={"assetId": asset_id},
                audit={"asset_id": asset_id, "revision_id": rev_id, "payload_bytes_delta": delta,
                       "metadata_bytes_delta": asset["metadata_bytes"]},
            )

        return self._commit(caller, op="library.assets.update", op_type="asset_update", idem=idem, fn=fn,
                            payload_write=has_payload, metadata_bytes=json_bytes({k: body[k] for k in body if k != "payload"}))

    def delete_asset(self, asset_id: str, identity: Any, if_match: Optional[str],
                     idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        idem = self._idem(idempotency_key, op="library.assets.delete", resource=asset_id, method="DELETE",
                          path=f"/bff/agora/library/assets/{asset_id}", if_match=if_match, body=None)

        def fn(tx: Any) -> LibraryOpResult:
            now = self._now()
            asset = self._load_asset(tx, asset_id, caller, owner_only=True)
            self._require_if_match(if_match, asset["etag"])
            releases = [r for r in tx.releases.values() if r["asset_id"] == asset_id]
            installs = [i for i in tx.installations.values() if i["asset_id"] == asset_id]
            if not releases and not installs:
                for rid in [r for r, v in tx.revisions.items() if v["asset_id"] == asset_id]:
                    del tx.revisions[rid]
                for gid in [g for g, v in tx.grants.items() if v["asset_id"] == asset_id]:
                    del tx.grants[gid]
                for cid in [c for c, v in tx.collections.items() if v["asset_id"] == asset_id]:
                    del tx.collections[cid]
                for sk in [k for k, v in tx.search_rows.items() if v["asset_id"] == asset_id]:
                    del tx.search_rows[sk]
                del tx.assets[asset_id]
                outcome = "deleted"
            else:
                referenced = tx._referenced_revision_ids() - {asset.get("current_draft_revision_id")}
                for rid in [r for r, v in tx.revisions.items()
                            if v["asset_id"] == asset_id and v["revision_kind"] == "private_draft" and r not in referenced]:
                    del tx.revisions[rid]
                asset.update(status="deleted_tombstone", current_draft_revision_id=None, deleted_at=now)
                self._touch_asset(asset, now)
                self._reindex_asset(tx, asset, now)
                outcome = "tombstoned"
            return LibraryOpResult(
                status=200, etag=None, body={"assetId": asset_id, "result": outcome}, ref={"assetId": asset_id},
                audit={"asset_id": asset_id, "summary": {"result": outcome}},
            )

        return self._commit(caller, op="library.assets.delete", op_type="asset_delete", idem=idem, fn=fn)

    # ------------------------------------------------------------------
    # publish preview / release
    # ------------------------------------------------------------------

    @staticmethod
    def _token_secret() -> bytes:
        return os.environ.get("AGORA_LIBRARY_CONFIRMATION_SECRET", "agora-library-confirmation-v1").encode()

    def _token(self, caller: Dict[str, Any], asset_id: str, draft_rev: str, digest: str, visibility: str, expires: str) -> str:
        msg = canonical_json([caller["tenant_id"], caller["user_id"], asset_id, draft_rev, digest, visibility, expires])
        sig = hmac.new(self._token_secret(), msg.encode(), hashlib.sha256).hexdigest()
        return f"{expires}.{sig}"

    @staticmethod
    def _sanitize_meta(fields: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
        """Scan free-text metadata. List members that are forbidden are dropped; scalar strings are reported."""
        clean: Dict[str, Any] = {}
        hits: List[str] = []
        for key, value in fields.items():
            if isinstance(value, list):
                kept = []
                for i, item in enumerate(value):
                    if isinstance(item, str) and (_forbidden_string(item) or scan_forbidden({"v": item})):
                        hits.append(f"$.{key}[{i}]")
                    else:
                        kept.append(item)
                clean[key] = kept
            else:
                if isinstance(value, str) and (_forbidden_string(value) or scan_forbidden({"v": value})):
                    hits.append(f"$.{key}")
                clean[key] = value
        return clean, hits

    def _listing_fields(self, asset: Dict[str, Any], body: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "title": asset["title"], "description": asset["description"],
            "listingTitle": body.get("listingTitle") or asset["title"],
            "listingSummary": body.get("listingSummary") or asset["description"],
            "categories": list(body.get("categories", asset["categories"]) or []),
            "tags": list(body.get("tags", asset["tags"]) or []),
        }

    def _preview(self, tx: Any, asset: Dict[str, Any], caller: Dict[str, Any], body: Dict[str, Any]) -> Dict[str, Any]:
        visibility = str(body.get("targetVisibility") or "")
        if visibility not in VISIBILITIES:
            raise validation("library_visibility_invalid", "targetVisibility must be shared or tenant_published")
        draft = tx.revisions.get(asset.get("current_draft_revision_id") or "")
        if draft is None:
            raise conflict("library_no_draft", "Asset has no draft revision to publish")
        sanitized, redacted = redact(draft["canonical_payload"])
        _min, slotinfo, widgets = self._validate_payload(asset["asset_kind"], sanitized, declared_sensitivity=draft["sensitivity"])
        _meta, meta_hits = self._sanitize_meta(self._listing_fields(asset, body))
        slots_clean, slot_red = redact(slotinfo["slots"], "$.parameter_slots")
        slotinfo = {**slotinfo, "slots": slots_clean}
        redacted = list(redacted) + [f"$.metadata{h[1:]}" for h in meta_hits] + slot_red
        digest = sha256_hex({
            "asset_id": asset["asset_id"], "draft_revision_id": draft["revision_id"], "visibility": visibility,
            "content_sha256": sha256_hex(sanitized), "redacted": redacted,
        })
        expires = _iso(_parse(self._now()) + timedelta(seconds=B.PUBLISH_CONFIRMATION_TTL_SECONDS))
        return {
            "sanitized": sanitized, "redacted": redacted, "digest": digest, "visibility": visibility,
            "draft": draft, "slots": slotinfo["slots"], "widgets": widgets, "expires": expires,
        }

    def preview_publish(self, asset_id: str, body: Dict[str, Any], identity: Any) -> Dict[str, Any]:
        caller = self._caller(identity)

        def run(tx: Any) -> Dict[str, Any]:
            asset = self._load_asset(tx, asset_id, caller, owner_only=True)
            p = self._preview(tx, asset, caller, body)
            return {
                "assetId": asset_id, "sanitizedPayload": p["sanitized"], "redactedFields": p["redacted"],
                "audienceSummary": {"visibility": p["visibility"], "tenantId": caller["tenant_id"]},
                "sanitizationRequired": bool(p["redacted"]), "previewDigest": p["digest"],
                "confirmationToken": self._token(caller, asset_id, p["draft"]["revision_id"], p["digest"],
                                                 p["visibility"], p["expires"]),
                "expiresAt": p["expires"],
            }

        return self.store.library_read(run, tenant_id=caller["tenant_id"])

    def publish_release(self, asset_id: str, body: Dict[str, Any], identity: Any, if_match: Optional[str],
                        idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        idem = self._idem(idempotency_key, op="library.releases.publish", resource=asset_id, method="POST",
                          path=f"/bff/agora/library/assets/{asset_id}/releases", if_match=if_match, body=body)
        listing = {k: body.get(k) for k in ("listingTitle", "listingSummary", "categories", "tags", "releaseVersion")}

        def fn(tx: Any) -> LibraryOpResult:
            now = self._now()
            asset = self._load_asset(tx, asset_id, caller, owner_only=True)
            self._require_if_match(if_match, asset["etag"])
            p = self._preview(tx, asset, caller, body)
            token = str(body.get("confirmationToken") or "")
            expires, _, sig = token.partition(".")
            expected = self._token(caller, asset_id, p["draft"]["revision_id"], str(body.get("previewDigest") or ""),
                                   p["visibility"], expires)
            if not sig or not hmac.compare_digest(expected, token):
                raise conflict("library_publish_confirmation_invalid", "Publish confirmation is missing or invalid")
            if expires <= now:
                raise conflict("library_publish_confirmation_expired", "Publish confirmation expired; preview again")
            if body.get("previewDigest") != p["digest"]:
                raise conflict("library_publish_preview_stale", "Draft changed after the publish preview")
            if tx.tenant_release_count(caller["tenant_id"]) >= B.LIBRARY_MAX_TENANT_RELEASES:
                raise quota_error("library_quota_reached", "Tenant release limit (10,000) reached")
            number = asset["latest_release_number"] + 1
            version = str(body.get("releaseVersion") or f"1.0.{number - 1}")
            if not SEMVER.match(version):
                raise validation("library_unpinned_dependency_rejected", "releaseVersion must be exact SemVer X.Y.Z")
            if any(r["asset_id"] == asset_id and r["release_version"] == version for r in tx.releases.values()):
                raise conflict("library_release_version_exists", f"Release version {version} already exists")
            compat = str(body.get("compatibilityClass") or "minor")
            if compat not in ("patch", "minor", "major"):
                raise validation("library_metadata_invalid", "compatibilityClass must be patch|minor|major")
            title = str(body.get("listingTitle") or asset["title"])
            summary = str(body.get("listingSummary") or asset["description"])
            categories = self._clean_list(body.get("categories", asset["categories"]), limit=8, field="categories")
            tags = self._clean_list(body.get("tags", asset["tags"]), limit=16, field="tags")
            _clean, meta_hits = self._sanitize_meta(
                {"title": asset["title"], "description": asset["description"], "listingTitle": title,
                 "listingSummary": summary, "categories": categories, "tags": tags})
            if meta_hits:
                raise validation("library_publish_forbidden_metadata",
                                 "Listing metadata contains forbidden content", paths=meta_hits[:20])
            if not (1 <= len(title) <= 160) or len(summary) > 2000:
                raise validation("library_metadata_invalid", "listing title/summary out of bounds")
            rev = self._new_revision(
                tx, caller, asset, kind=asset["asset_kind"], payload=p["sanitized"], revision_kind="sanitized_publication",
                sensitivity=p["draft"]["sensitivity"], slots=p["slots"], now=now, can_export=asset["can_export"])
            lock = self._build_lock(asset["asset_kind"], p["sanitized"], p["widgets"], revision_id=rev["revision_id"],
                                    content_sha=rev["content_sha256"])
            rev["dependency_lock"] = lock
            rev["required_sources"] = sorted({d["data_source_id"] for d in lock["data_requirements"] if d["data_source_id"]})
            listing_row = {"t": title, "s": summary, "c": categories, "g": tags}
            if json_bytes(listing_row) > B.LIBRARY_MAX_RELEASE_LISTING_BYTES:
                raise validation("library_metadata_invalid", "listing metadata exceeds 8 KiB")
            rel_id = _short("librel")
            rel = {
                "release_id": rel_id, "asset_id": asset_id, "tenant_id": caller["tenant_id"],
                "publisher_user_id": caller["user_id"], "release_number": number, "release_version": version,
                "compatibility_class": compat, "revision_id": rev["revision_id"], "content_sha256": rev["content_sha256"],
                "dependency_lock": lock, "publication_state": "published", "visibility": p["visibility"],
                "listing_title": title, "listing_summary": summary, "categories": categories, "tags": tags,
                "thumbnail_ref": None, "replacement_release_id": None, "deprecation_reason": None,
                "revocation_reason": None, "revoked_at": None, "revoked_by": None, "unlisted_at": None,
                "listing_bytes": json_bytes(listing_row), "published_at": now, "updated_at": now,
                "retired_prunable_after": None,
            }
            tx.releases[rel_id] = rel
            asset.update(visibility=p["visibility"], status="active", latest_release_id=rel_id, latest_release_number=number)
            for g in body.get("grants") or []:
                self._upsert_grant(tx, asset, caller, g, now)
            self._touch_asset(asset, now)
            self._reindex_asset(tx, asset, now)
            return LibraryOpResult(
                status=201, etag=asset["etag"], body={"release": self._release_view(rel)}, ref={"releaseId": rel_id},
                audit={"asset_id": asset_id, "release_id": rel_id, "revision_id": rev["revision_id"],
                       "payload_bytes_delta": rev["payload_bytes"], "metadata_bytes_delta": rel["listing_bytes"],
                       "summary": {"visibility": p["visibility"], "releaseVersion": version,
                                   "redactedCount": len(p["redacted"])}},
            )

        return self._commit(caller, op="library.releases.publish", op_type="release_publish", idem=idem, fn=fn,
                            payload_write=True, metadata_bytes=json_bytes(listing))

    def get_release(self, release_id: str, identity: Any) -> Dict[str, Any]:
        caller = self._caller(identity)

        def run(tx: Any) -> Dict[str, Any]:
            rel = self._load_release(tx, release_id, caller)
            view = self._release_view(rel)
            newer = self._newer_release(tx, rel, caller)
            view["compatibility"] = self._compat_for(tx, rel, caller)
            view["newerRelease"] = self._release_summary(newer)
            view["callerPermission"] = {1: "view", 2: "install", 3: "export"}.get(self._release_permission(tx, rel, caller))
            return view

        return self.store.library_read(run, tenant_id=caller["tenant_id"])

    @staticmethod
    def _release_summary(rel: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if rel is None:
            return None
        return {"releaseId": rel["release_id"], "releaseVersion": rel["release_version"],
                "compatibilityClass": rel["compatibility_class"]}

    def _newer_release(self, tx: Any, rel: Dict[str, Any], caller: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        candidates = [
            r for r in tx.releases.values()
            if r["asset_id"] == rel["asset_id"] and r["release_number"] > rel["release_number"]
            and r["publication_state"] == "published" and self._release_readable(tx, r, caller)
        ]
        return max(candidates, key=lambda r: r["release_number"], default=None)

    def _compat_for(self, tx: Any, rel: Dict[str, Any], caller: Dict[str, Any]) -> Dict[str, Any]:
        _entries, checksum, version = self._registry(rel["dependency_lock"]["registry"]["registry_version"])
        drift = rel["dependency_lock"]["registry"]["registry_checksum"] != checksum
        allowed = self._allowed_sources(caller)
        missing = sorted(
            d["data_source_id"] for d in rel["dependency_lock"].get("data_requirements", [])
            if allowed is not None and d["data_source_id"] not in allowed
        )
        status = "incompatible" if drift else ("requires_upgrade" if missing else (
            "deprecated" if rel["publication_state"] == "deprecated" else "compatible"))
        return {"status": status, "registryDrift": drift, "missingSources": missing}

    def _allowed_sources(self, caller: Dict[str, Any]) -> Optional[Set[str]]:
        """Fail-closed: no provider / None / provider error => empty allowlist (never allow-all)."""
        if self.entitlement_fn is None:
            return set()
        try:
            if getattr(self.entitlement_fn, "accepts_claimed_sources", False):
                allowed = self.entitlement_fn(
                    caller["tenant_id"], caller["user_id"], claimed_sources=caller.get("claimed_sources", ()))
            else:
                allowed = self.entitlement_fn(caller["tenant_id"], caller["user_id"])
        except Exception:
            return set()
        return set() if allowed is None else allowed

    def _missing_source_widgets(self, caller: Dict[str, Any], lock: Dict[str, Any],
                                deselected: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
        """Widgets of ``lock`` whose data source the recipient is not entitled to (deselected ones excluded)."""
        allowed = self._allowed_sources(caller)
        if allowed is None:
            return []
        deselected = deselected or set()
        return [
            {"widgetId": c["widget_slot_id"], "reason": "library_source_entitlement_missing"}
            for c, d in zip(lock.get("constituent_widgets", []), lock.get("data_requirements", []))
            if d["data_source_id"] not in allowed and c["widget_slot_id"] not in deselected
        ]

    def _assert_entitled(self, caller: Dict[str, Any], lock: Dict[str, Any], deselected: Optional[Set[str]] = None) -> None:
        if self._missing_source_widgets(caller, lock, deselected):
            raise LibraryError(422, "BUSINESS_RULE_VIOLATION", "library_source_entitlement_missing",
                               "Required data sources are not available to the recipient")

    def _put_preview(self, tx: Any, row: Dict[str, Any], now: str) -> None:
        """Store a preview row with TTL; evict the oldest pending previews of the user beyond the cap."""
        row["expires_at"] = _iso_after(now, B.LIBRARY_PREVIEW_TTL_SECONDS)
        mine = sorted(
            (p for p in tx.previews.values()
             if p["tenant_id"] == row["tenant_id"] and p["user_id"] == row["user_id"]),
            key=lambda p: str(p.get("created_at") or ""))
        overflow = len(mine) - (B.LIBRARY_MAX_PENDING_PREVIEWS_PER_USER - 1)
        for old in mine[:max(overflow, 0)]:
            tx.previews.pop(old["preview_id"], None)
        tx.previews[row["preview_id"]] = row

    @staticmethod
    def _preview_live(prev: Dict[str, Any], now: str) -> bool:
        return not prev.get("expires_at") or str(prev["expires_at"]) > now

    # ------------------------------------------------------------------
    # release lifecycle (deprecate / unlist / revoke)
    # ------------------------------------------------------------------

    def _lifecycle(self, release_id: str, identity: Any, idempotency_key: Optional[str], *, action: str,
                   body: Optional[Dict[str, Any]]) -> AtomicCommitResult:
        caller = self._caller(identity)
        body = body or {}
        idem = self._idem(idempotency_key, op=f"library.releases.{action}", resource=release_id, method="POST",
                          path=f"/bff/agora/library/releases/{release_id}/{action}", if_match=None, body=body)

        def fn(tx: Any) -> LibraryOpResult:
            now = self._now()
            rel = tx.releases.get(release_id)
            if rel is None or rel["tenant_id"] != caller["tenant_id"]:
                raise not_found("library release")
            is_publisher = rel["publisher_user_id"] == caller["user_id"]
            if action == "revoke":
                if AGORA_SECURITY_REVOKE_PERMISSION not in caller["permissions"]:
                    raise LibraryError(403, "FORBIDDEN", "library_admin_required",
                                       f"Revocation requires the {AGORA_SECURITY_REVOKE_PERMISSION} permission")
            elif not (is_publisher or self._is_admin(caller)):
                if not self._release_readable(tx, rel, caller):
                    raise not_found("library release")
                raise LibraryError(403, "FORBIDDEN", "library_owner_required", "Only the publisher or an admin may do this")
            state = rel["publication_state"]
            if action == "deprecate":
                if state != "published":
                    raise conflict("library_release_state_invalid", f"Cannot deprecate a {state} release")
                repl = body.get("replacementReleaseId")
                if repl is not None:
                    target = tx.releases.get(str(repl))
                    if target is None or target["asset_id"] != rel["asset_id"] or target["publication_state"] != "published":
                        raise validation("library_replacement_invalid", "replacementReleaseId must be a published release of the same asset")
                rel.update(publication_state="deprecated", replacement_release_id=repl,
                           deprecation_reason=str(body.get("reason") or "")[:500] or None)
            elif action == "unlist":
                if state not in ("published", "deprecated"):
                    raise conflict("library_release_state_invalid", f"Cannot unlist a {state} release")
                rel.update(publication_state="unlisted", unlisted_at=now,
                           retired_prunable_after=_iso(_parse(now) + timedelta(seconds=B.RETIRED_RELEASE_PRUNE_SECONDS)))
            else:  # revoke
                if state == "revoked":
                    raise conflict("library_release_state_invalid", "Release is already revoked")
                rel.update(publication_state="revoked", revoked_at=now, revoked_by=caller["user_id"],
                           revocation_reason=str(body.get("reason") or "")[:500] or None, retired_prunable_after=None)
                for ins in tx.installations.values():
                    if ins["release_id"] == release_id and ins["status"] == "active":
                        ins["status"] = "revoked_blocked"
                        ins["updated_at"] = now
            rel["updated_at"] = now
            asset = tx.assets.get(rel["asset_id"])
            if asset is not None:
                self._touch_asset(asset, now)
                self._reindex_asset(tx, asset, now)
            return LibraryOpResult(body={"release": self._release_view(rel)}, ref={"releaseId": release_id},
                                   audit={"asset_id": rel["asset_id"], "release_id": release_id,
                                          "summary": {"action": action, "from": state}})

        return self._commit(caller, op=f"library.releases.{action}", op_type=f"release_{action}", idem=idem, fn=fn)

    def deprecate_release(self, release_id: str, body: Optional[Dict[str, Any]], identity: Any, key: Optional[str] = None):
        return self._lifecycle(release_id, identity, key, action="deprecate", body=body)

    def unlist_release(self, release_id: str, identity: Any, key: Optional[str] = None):
        return self._lifecycle(release_id, identity, key, action="unlist", body=None)

    def revoke_release(self, release_id: str, body: Optional[Dict[str, Any]], identity: Any, key: Optional[str] = None):
        return self._lifecycle(release_id, identity, key, action="revoke", body=body)

    # ------------------------------------------------------------------
    # grants
    # ------------------------------------------------------------------

    def _upsert_grant(self, tx: Any, asset: Dict[str, Any], caller: Dict[str, Any], body: Dict[str, Any], now: str) -> Dict[str, Any]:
        ptype, pid, perm = str(body.get("principalType") or ""), str(body.get("principalId") or ""), str(body.get("permission") or "")
        if ptype not in ("user", "role", "group") or perm not in PERM_RANK or not (1 <= len(pid) <= 128):
            raise validation("library_grant_invalid", "principalType/principalId/permission are invalid")
        if body.get("tenantId") not in (None, caller["tenant_id"]) or ":" in pid and pid.split(":", 1)[0] != caller["tenant_id"]:
            raise validation("library_grant_cross_tenant", "Grants must stay inside the caller's tenant")
        for grant in tx.grants.values():
            if (grant["asset_id"] == asset["asset_id"] and not grant.get("revoked_at")
                    and grant["principal_type"] == ptype and grant["principal_id"] == pid):
                grant["permission"] = perm
                return grant
        gid = _short("libgr")
        row = {"grant_id": gid, "asset_id": asset["asset_id"], "tenant_id": caller["tenant_id"], "principal_type": ptype,
               "principal_id": pid, "permission": perm, "granted_by_user_id": caller["user_id"], "created_at": now,
               "revoked_at": None}
        tx.grants[gid] = row
        return row

    @staticmethod
    def _grant_view(g: Dict[str, Any]) -> Dict[str, Any]:
        return {"grantId": g["grant_id"], "assetId": g["asset_id"], "principalType": g["principal_type"],
                "principalId": g["principal_id"], "permission": g["permission"], "createdAt": g["created_at"],
                "revokedAt": g.get("revoked_at")}

    def put_grant(self, asset_id: str, body: Dict[str, Any], identity: Any, if_match: Optional[str],
                  idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        idem = self._idem(idempotency_key, op="library.grants.put", resource=asset_id, method="PUT",
                          path=f"/bff/agora/library/assets/{asset_id}/grants", if_match=if_match, body=body)

        def fn(tx: Any) -> LibraryOpResult:
            now = self._now()
            asset = self._load_asset(tx, asset_id, caller, owner_only=True)
            self._require_if_match(if_match, asset["etag"])
            grant = self._upsert_grant(tx, asset, caller, body, now)
            self._touch_asset(asset, now)
            self._reindex_asset(tx, asset, now)
            return LibraryOpResult(etag=asset["etag"], body={"grant": self._grant_view(grant)}, ref={"assetId": asset_id},
                                   audit={"asset_id": asset_id, "summary": {"principalType": grant["principal_type"],
                                                                           "permission": grant["permission"]}})

        return self._commit(caller, op="library.grants.put", op_type="grant_put", idem=idem, fn=fn,
                            metadata_bytes=json_bytes(body))

    def revoke_grant(self, asset_id: str, grant_id: str, identity: Any, idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        idem = self._idem(idempotency_key, op="library.grants.delete", resource=grant_id, method="DELETE",
                          path=f"/bff/agora/library/assets/{asset_id}/grants/{grant_id}", if_match=None, body=None)

        def fn(tx: Any) -> LibraryOpResult:
            now = self._now()
            asset = self._load_asset(tx, asset_id, caller, owner_only=True)
            grant = tx.grants.get(grant_id)
            if grant is None or grant["asset_id"] != asset_id:
                raise not_found("library grant")
            if not grant.get("revoked_at"):
                grant["revoked_at"] = now
            self._touch_asset(asset, now)
            self._reindex_asset(tx, asset, now)
            return LibraryOpResult(etag=asset["etag"], body={"grant": self._grant_view(grant)}, ref={"assetId": asset_id},
                                   audit={"asset_id": asset_id, "summary": {"grantId": grant_id}})

        return self._commit(caller, op="library.grants.delete", op_type="grant_revoke", idem=idem, fn=fn)

    # ------------------------------------------------------------------
    # collections (bookmarks; never copy payload or grant access)
    # ------------------------------------------------------------------

    def _collection_view(self, tx: Any, col: Dict[str, Any], caller: Dict[str, Any]) -> Dict[str, Any]:
        asset = tx.assets.get(col["asset_id"])
        available = bool(asset and self._asset_readable(tx, asset, caller))
        view: Dict[str, Any] = {
            "entryId": col["collection_entry_id"], "assetId": col["asset_id"], "pinnedReleaseId": col.get("pinned_release_id"),
            "folderName": col["folder_name"], "personalTags": list(col["personal_tags"]),
            "followUpdates": col["follow_updates"], "accessStatus": "available" if available else "unavailable",
            "createdAt": col["created_at"], "updatedAt": col["updated_at"], "updateAvailable": None,
        }
        if available:
            view["title"] = asset["title"]
            pinned = tx.releases.get(col.get("pinned_release_id") or "")
            if pinned is not None:
                newer = self._newer_release(tx, pinned, caller)
                view["updateAvailable"] = self._release_summary(newer)  # computed at read time, no polling
        return view

    def list_collections(self, identity: Any) -> List[Dict[str, Any]]:
        caller = self._caller(identity)

        def run(tx: Any) -> List[Dict[str, Any]]:
            rows = [c for c in tx.collections.values()
                    if c["tenant_id"] == caller["tenant_id"] and c["user_id"] == caller["user_id"]]
            rows.sort(key=lambda c: c["updated_at"], reverse=True)
            return [self._collection_view(tx, c, caller) for c in rows]

        return self.store.library_read(run, tenant_id=caller["tenant_id"])

    def _col_fields(self, body: Dict[str, Any], current: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        cur = current or {}
        folder = body.get("folderName", cur.get("folder_name", "default"))
        if not isinstance(folder, str) or not (1 <= len(folder) <= 64):
            raise validation("library_metadata_invalid", "folderName must be 1..64 characters")
        follow = body.get("followUpdates", cur.get("follow_updates", False))
        if not isinstance(follow, bool):
            raise validation("library_metadata_invalid", "followUpdates must be boolean")
        return {"folder_name": folder, "personal_tags": self._clean_list(
            body.get("personalTags", cur.get("personal_tags")), limit=16, field="personalTags"), "follow_updates": follow}

    def _index_collection(self, tx: Any, col: Dict[str, Any], now: str) -> None:
        asset = tx.assets.get(col["asset_id"])
        key = f"col:{col['tenant_id']}:{col['user_id']}:{col['asset_id']}"
        if asset is None:
            tx.search_rows.pop(key, None)
            return
        tx.search_rows[key] = self._search_row(
            key=key, entry_kind="collection_entry", asset=asset, release=tx.releases.get(col.get("pinned_release_id") or ""),
            owner_scope=col["user_id"], visibility="private", now=now)

    def add_collection_entry(self, body: Dict[str, Any], identity: Any, idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        idem = self._idem(idempotency_key, op="library.collections.add", resource=caller["user_id"], method="POST",
                          path="/bff/agora/library/collections", if_match=None, body=body)
        fields = self._col_fields(body)

        def fn(tx: Any) -> LibraryOpResult:
            now = self._now()
            asset = self._load_asset(tx, str(body.get("assetId") or ""), caller)
            pinned = body.get("releaseId")
            if pinned is not None:
                self._load_release(tx, str(pinned), caller)
            mine = [c for c in tx.collections.values() if c["tenant_id"] == caller["tenant_id"] and c["user_id"] == caller["user_id"]]
            if any(c["asset_id"] == asset["asset_id"] for c in mine):
                raise conflict("library_collection_exists", "Asset is already in the collection")
            if len(mine) >= B.LIBRARY_MAX_COLLECTIONS_PER_USER:
                raise quota_error("library_quota_reached", "Collection limit (200 per user) reached")
            col = {"collection_entry_id": _short("libcol"), "tenant_id": caller["tenant_id"], "user_id": caller["user_id"],
                   "asset_id": asset["asset_id"], "pinned_release_id": pinned, **fields, "created_at": now, "updated_at": now}
            col["record_bytes"] = json_bytes(col)
            if col["record_bytes"] > B.LIBRARY_MAX_ROW_BYTES:
                raise validation("library_metadata_invalid", "collection entry exceeds 4 KiB")
            tx.collections[col["collection_entry_id"]] = col
            self._index_collection(tx, col, now)
            return LibraryOpResult(status=201, body={"entry": self._collection_view(tx, col, caller)},
                                   ref={"entryId": col["collection_entry_id"]},
                                   audit={"asset_id": asset["asset_id"], "metadata_bytes_delta": col["record_bytes"]})

        return self._commit(caller, op="library.collections.add", op_type="collection_add", idem=idem, fn=fn,
                            metadata_bytes=json_bytes(body))

    def _own_collection(self, tx: Any, entry_id: str, caller: Dict[str, Any]) -> Dict[str, Any]:
        col = tx.collections.get(entry_id)
        if col is None or col["tenant_id"] != caller["tenant_id"] or col["user_id"] != caller["user_id"]:
            raise not_found("collection entry")
        return col

    def update_collection_entry(self, entry_id: str, body: Dict[str, Any], identity: Any,
                                idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        idem = self._idem(idempotency_key, op="library.collections.update", resource=entry_id, method="PATCH",
                          path=f"/bff/agora/library/collections/{entry_id}", if_match=None, body=body)

        def fn(tx: Any) -> LibraryOpResult:
            now = self._now()
            col = self._own_collection(tx, entry_id, caller)
            col.update(self._col_fields(body, col))
            col["updated_at"] = now
            col["record_bytes"] = json_bytes({k: v for k, v in col.items() if k != "record_bytes"})
            self._index_collection(tx, col, now)
            return LibraryOpResult(body={"entry": self._collection_view(tx, col, caller)}, ref={"entryId": entry_id},
                                   audit={"asset_id": col["asset_id"]})

        return self._commit(caller, op="library.collections.update", op_type="collection_update", idem=idem, fn=fn,
                            metadata_bytes=json_bytes(body))

    def remove_collection_entry(self, entry_id: str, identity: Any, idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        idem = self._idem(idempotency_key, op="library.collections.delete", resource=entry_id, method="DELETE",
                          path=f"/bff/agora/library/collections/{entry_id}", if_match=None, body=None)

        def fn(tx: Any) -> LibraryOpResult:
            col = self._own_collection(tx, entry_id, caller)
            del tx.collections[entry_id]
            tx.search_rows.pop(f"col:{col['tenant_id']}:{col['user_id']}:{col['asset_id']}", None)
            return LibraryOpResult(body={"entryId": entry_id, "removed": True}, ref={"entryId": entry_id},
                                   audit={"asset_id": col["asset_id"]})

        return self._commit(caller, op="library.collections.delete", op_type="collection_remove", idem=idem, fn=fn)

    # ------------------------------------------------------------------
    # export / import (agora.library.package.v1, <= 256 KiB)
    # ------------------------------------------------------------------

    def _build_package(self, tx: Any, caller: Dict[str, Any], *, asset_id: Optional[str], release_id: Optional[str]) -> Dict[str, Any]:
        if release_id:
            rel = self._load_release(tx, release_id, caller)
            asset = tx.assets.get(rel["asset_id"])
            rev = tx.revisions.get(rel["revision_id"])
            perm = self._release_permission(tx, rel, caller)
            lock = copy.deepcopy(rel["dependency_lock"])
            origin = rel["release_id"]
            title, desc = rel["listing_title"], rel["listing_summary"]
        else:
            asset = self._load_asset(tx, str(asset_id), caller)
            if not self._asset_owner(asset, caller):
                perm = self._grant_rank(tx, asset["asset_id"], caller)
                latest = tx.releases.get(asset.get("latest_release_id") or "")
                if latest is None:
                    raise not_found("library asset")
                return self._build_package(tx, caller, asset_id=None, release_id=latest["release_id"])
            perm = 3
            rev = tx.revisions.get(asset.get("current_draft_revision_id") or "")
            lock = copy.deepcopy(rev["dependency_lock"]) if rev else {}
            origin = None
            title, desc = asset["title"], asset["description"]
        if asset is None or rev is None:
            raise not_found("library asset")
        if perm < PERM_RANK["export"]:
            if perm >= 1:
                raise LibraryError(403, "FORBIDDEN", "library_export_permission_required", "Export permission is required")
            raise not_found("library asset")
        sensitivity = rev["sensitivity"]
        if sensitivity == "restricted":
            raise LibraryError(403, "FORBIDDEN", "library_export_forbidden_by_sensitivity",
                               "Restricted widgets cannot be exported")
        if sensitivity == "broker_sensitive" and os.environ.get("AGORA_LIBRARY_ALLOW_BROKER_STRUCTURAL_EXPORT") != "1":
            raise LibraryError(403, "FORBIDDEN", "library_export_forbidden_by_sensitivity",
                               "Broker-sensitive widgets cannot be exported by tenant policy")
        if not rev["can_export"] and not asset["can_export"]:
            raise LibraryError(403, "FORBIDDEN", "library_export_not_permitted", "This asset is not marked exportable")
        payload, redacted = redact(rev["canonical_payload"])
        meta_clean, meta_hits = self._sanitize_meta(
            {"title": title, "description": desc, "categories": list(asset["categories"]), "tags": list(asset["tags"])})
        if any(h in ("$.title", "$.description") for h in meta_hits):
            raise validation("library_export_forbidden_metadata", "Title or description contains forbidden content",
                             paths=meta_hits[:20])
        redacted = list(redacted) + [f"$.metadata{h[1:]}" for h in meta_hits]
        slots_clean, slot_red = redact(copy.deepcopy(rev["parameter_slots"]), "$.parameter_slots")
        redacted += slot_red
        if not lock:
            _m, _s, widgets = self._validate_payload(asset["asset_kind"], payload)
            lock = self._build_lock(asset["asset_kind"], payload, widgets, revision_id="export", content_sha=sha256_hex(payload))
        content_sha = sha256_hex(payload)
        lock.setdefault("content", {})["content_sha256"] = content_sha
        envelope = {
            "package_schema": PACKAGE_SCHEMA, "asset_kind": asset["asset_kind"], "title": title, "description": desc,
            "categories": meta_clean["categories"], "tags": meta_clean["tags"],
            "canonical_schema_id": rev["canonical_schema_id"], "payload": payload, "content_sha256": content_sha,
            "dependency_lock": lock, "parameter_slots": slots_clean,
            "sensitivity": sensitivity, "can_export": True, "origin_release_id": origin,
        }
        envelope["package_sha256"] = sha256_hex(envelope)
        if json_bytes(envelope) > B.LIBRARY_MAX_PORTABLE_PACKAGE_BYTES:
            raise LibraryError(413, "REQUEST_TOO_LARGE", "library_package_too_large", "Package exceeds 256 KiB")
        return {"package": envelope, "redactedFields": redacted, "assetId": asset["asset_id"]}

    def export_package(self, identity: Any, *, asset_id: Optional[str] = None, release_id: Optional[str] = None,
                       idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        resource = release_id or str(asset_id)
        path = (f"/bff/agora/library/releases/{release_id}/export" if release_id
                else f"/bff/agora/library/assets/{asset_id}/export")
        idem = self._idem(idempotency_key, op="library.export", resource=resource, method="POST", path=path,
                          if_match=None, body=None)

        def fn(tx: Any) -> LibraryOpResult:
            built = self._build_package(tx, caller, asset_id=asset_id, release_id=release_id)
            return LibraryOpResult(
                body=built, ref={"exportOf": {"assetId": asset_id, "releaseId": release_id}},
                audit={"asset_id": built["assetId"], "release_id": release_id,
                       "summary": {"bytes": json_bytes(built["package"]), "redacted": len(built["redactedFields"])}})

        return self._commit(caller, op="library.export", op_type="export", idem=idem, fn=fn)

    def import_package(self, body: Any, identity: Any, idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        # 1. byte ceiling before any further processing
        raw = canonical_json(body)
        if len(raw.encode("utf-8")) > B.LIBRARY_MAX_PORTABLE_PACKAGE_BYTES:
            raise LibraryError(413, "REQUEST_TOO_LARGE", "library_package_too_large", "Package exceeds 256 KiB")
        pkg = body.get("package") if isinstance(body, dict) and set(body) == {"package"} else body
        # 2. closed schema
        if not isinstance(pkg, dict) or set(pkg) - _PACKAGE_KEYS or pkg.get("package_schema") != PACKAGE_SCHEMA:
            raise validation("library_import_schema_invalid", "Package does not match agora.library.package.v1")
        for key in ("asset_kind", "title", "payload", "content_sha256", "dependency_lock", "sensitivity", "package_sha256"):
            if key not in pkg:
                raise validation("library_import_schema_invalid", f"Package is missing {key}")
        if pkg["asset_kind"] not in ASSET_KINDS or not isinstance(pkg["payload"], dict):
            raise validation("library_import_schema_invalid", "asset_kind or payload is invalid")
        # 3. digests
        without = {k: v for k, v in pkg.items() if k != "package_sha256"}
        if sha256_hex(pkg["payload"]) != pkg["content_sha256"] or sha256_hex(without) != pkg["package_sha256"]:
            raise validation("library_import_digest_mismatch", "Package digest does not match its content")
        # 4. forbidden content scanner (no outbound fetch ever happens here)
        hits = scan_forbidden(pkg["payload"]) + scan_forbidden(
            {k: pkg.get(k) for k in ("title", "description", "categories", "tags")})
        if hits:
            raise validation("library_import_forbidden_content", "Package contains forbidden content", paths=hits[:20])
        # 5. canonical validation + pinning + no sensitivity downgrade
        if not isinstance(pkg["dependency_lock"], dict):
            raise validation("library_import_schema_invalid", "dependency_lock must be an object")
        self._assert_pinned(pkg["dependency_lock"])
        minimum, slotinfo, widgets = self._validate_payload(pkg["asset_kind"], pkg["payload"], declared_sensitivity=pkg["sensitivity"])
        meta = self._metadata({"title": pkg["title"], "description": pkg.get("description", ""),
                               "categories": pkg.get("categories"), "tags": pkg.get("tags")})
        lock_registry = (pkg["dependency_lock"].get("registry") or {})
        if not isinstance(lock_registry, dict):
            raise validation("library_import_schema_invalid", "dependency_lock.registry must be an object")
        try:
            _e, checksum, _v = self._registry(str(lock_registry.get("registry_version") or ""))
        except KeyError:
            raise validation("library_schema_or_registry_incompatible", "Unknown registry release")
        if lock_registry.get("registry_checksum") != checksum:
            raise validation("library_schema_or_registry_incompatible", "Registry checksum drift")
        idem = self._idem(idempotency_key, op="library.import", resource=caller["user_id"], method="POST",
                          path="/bff/agora/library/import", if_match=None, body={"package_sha256": pkg["package_sha256"]})

        def fn(tx: Any) -> LibraryOpResult:
            now = self._now()
            origin_id = pkg.get("origin_release_id")
            origin = tx.releases.get(origin_id) if origin_id else None
            # 6. revocation check
            if origin is not None and origin["tenant_id"] == caller["tenant_id"] and origin["publication_state"] == "revoked":
                raise conflict("library_release_revoked", "The package originates from a revoked release",
                               revoked_dependency=True)
            # 7. entitlements (records gaps, never grants rights)
            allowed = self._allowed_sources(caller)
            unavailable = sorted({str(w.get("dataSource")) for w in widgets
                                  if allowed is not None and str(w.get("dataSource")) not in allowed})
            missing = sorted({str(w.get("widgetType")) for w in widgets
                              if allowed is not None and str(w.get("dataSource")) not in allowed})
            if self._user_asset_count(tx, caller) >= B.LIBRARY_MAX_ASSETS_PER_USER:
                raise quota_error("library_quota_reached", "Saved asset limit (50 per user) reached")
            verified = bool(origin is not None and origin["tenant_id"] == caller["tenant_id"]
                            and origin["content_sha256"] == pkg["content_sha256"])
            asset_id = _short("liba")
            asset = {
                "asset_id": asset_id, "tenant_id": caller["tenant_id"], "owner_user_id": caller["user_id"],
                "asset_kind": pkg["asset_kind"], "visibility": "private", "status": "draft", **meta,
                "current_draft_revision_id": None, "latest_release_id": None, "latest_release_number": 0,
                "sensitivity": pkg["sensitivity"], "can_export": False, "origin_type": "imported",
                "origin_ref": origin_id if isinstance(origin_id, str) else None, "attribution_verified": verified,
                "metadata_bytes": json_bytes(meta), "created_at": now, "updated_at": now, "deleted_at": None, "etag_rev": 1,
                "import_report": {"missingDependencies": missing, "unavailableSources": unavailable},
            }
            tx.assets[asset_id] = asset
            rev = self._new_revision(tx, caller, asset, kind=pkg["asset_kind"], payload=pkg["payload"],
                                     revision_kind="private_draft", sensitivity=pkg["sensitivity"],
                                     slots=slotinfo["slots"], now=now, can_export=False)
            asset["current_draft_revision_id"] = rev["revision_id"]
            asset["etag"] = self._asset_etag(asset)
            self._reindex_asset(tx, asset, now)
            view = self._asset_view(asset, tx, caller, owner_view=True)
            return LibraryOpResult(status=201, etag=asset["etag"], body={"asset": view}, ref={"assetId": asset_id},
                                   audit={"asset_id": asset_id, "revision_id": rev["revision_id"],
                                          "payload_bytes_delta": rev["payload_bytes"], "summary": {"verified": verified}})

        return self._commit(caller, op="library.import", op_type="import", idem=idem, fn=fn, payload_write=True,
                            metadata_bytes=json_bytes(meta))

    def render_result(self, result: AtomicCommitResult, identity: Any) -> Dict[str, Any]:
        """Response body for a fresh or replayed commit: always the exact immutable stored response."""
        return result.response_body

    # ------------------------------------------------------------------
    # installations: preview / apply / upgrade / rollback / uninstall
    # ------------------------------------------------------------------

    def _access_any_state(self, tx: Any, rel: Dict[str, Any], caller: Dict[str, Any]) -> bool:
        if rel["tenant_id"] != caller["tenant_id"]:
            return False
        if rel["publisher_user_id"] == caller["user_id"] or rel["visibility"] == "tenant_published":
            return True
        return self._grant_rank(tx, rel["asset_id"], caller) >= 1

    def _check_installable(self, tx: Any, release_id: str, caller: Dict[str, Any], *, ack: bool) -> Dict[str, Any]:
        rel = tx.releases.get(release_id)
        if rel is None or not self._access_any_state(tx, rel, caller):
            raise not_found("library release")
        if self._release_permission(tx, rel, caller) < PERM_RANK["install"]:
            raise LibraryError(403, "FORBIDDEN", "library_install_permission_required",
                               "Install permission is required for this release")
        state = rel["publication_state"]
        if state == "revoked":
            raise conflict("library_release_revoked", "This release was revoked for safety reasons")
        if state in ("unlisted", "retired_tombstone"):
            raise conflict("library_release_unlisted", "This release is no longer available for new installs")
        if state == "deprecated" and not ack:
            raise LibraryError(409, "CONFIRMATION_REQUIRED", "library_release_deprecated_ack_required",
                               "Deprecated release requires acknowledgeDeprecation: true",
                               details={"replacementReleaseId": rel.get("replacement_release_id")})
        _e, checksum, _v = self._registry(rel["dependency_lock"]["registry"]["registry_version"])
        if rel["dependency_lock"]["registry"]["registry_checksum"] != checksum:
            raise validation("library_schema_or_registry_incompatible", "Registry checksum drift; install blocked")
        return rel

    @staticmethod
    def _set_path(widget: Dict[str, Any], path: str, value: Any) -> None:
        parts = path.split(".")
        node = widget
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise validation("library_slot_invalid", f"slot path {path!r} crosses a non-object")
        node[parts[-1]] = value

    def _bind_slots(self, slots: List[Dict[str, Any]], supplied: Dict[str, Any]) -> Dict[str, Any]:
        bindings: Dict[str, Any] = {}
        supplied = supplied or {}
        if not isinstance(supplied, dict):
            raise validation("library_slot_invalid", "parameterBindings must be an object")
        known = {str(sl.get("slot_id")) for sl in slots}
        unknown = set(supplied) - known
        if unknown:
            raise validation("library_slot_invalid", f"unknown slots {sorted(unknown)}")
        for slot in slots:
            sid = str(slot.get("slot_id"))
            if sid in supplied:
                value = supplied[sid]
                kind = slot.get("type")
                ok = {"string": isinstance(value, str), "number": isinstance(value, (int, float)) and not isinstance(value, bool),
                      "boolean": isinstance(value, bool)}.get(str(kind), True)
                if not ok or scan_forbidden({"v": value}) or not str(slot.get("path") or "").startswith("query."):
                    raise validation("library_slot_invalid", f"slot {sid} value or target is invalid")
                bindings[sid] = value
            elif slot.get("required"):
                raise validation("library_slot_invalid", f"slot {sid} is required")
        return bindings

    def _materialize(self, workspace: Dict[str, Any], rel: Dict[str, Any], rev: Dict[str, Any], bindings: Dict[str, Any],
                     *, target_view_id: Optional[str], now: str,
                     exclude: Optional[Set[str]] = None) -> Tuple[Dict[str, Any], List[str], List[str]]:
        """Return (new workspace, installed view ids, installed widget ids) — author scope is never copied."""
        suffix = uuid.uuid4().hex[:6]
        payload = copy.deepcopy(rev["canonical_payload"])
        ws = copy.deepcopy(workspace)
        existing_widget_ids = {w.get("id") for v in ws.get("views") or [] for w in v.get("widgets") or []}
        existing_view_ids = {v.get("id") for v in ws.get("views") or []}
        views_in = payload["views"] if rel["dependency_lock"]["content"]["canonical_schema_id"] == TEMPLATE_SCHEMA_ID else None
        installed_views: List[str] = []
        installed_widgets: List[str] = []
        exclude = exclude or set()
        if views_in is None:
            widgets_in = [payload]
        else:
            for v in views_in:  # deselected widgets never reach the recipient workspace
                v["widgets"] = [w for w in v.get("widgets") or [] if str(w.get("id")) not in exclude]
            widgets_in = [w for v in views_in for w in v.get("widgets") or []]
        id_map: Dict[str, str] = {}
        for widget in widgets_in:
            old = str(widget.get("id"))
            new = f"{old}_lib_{suffix}"
            while new in existing_widget_ids:
                new += "x"
            id_map[old] = new
            widget["id"] = new
            installed_widgets.append(new)
        for slot in rev.get("parameter_slots") or []:
            sid = str(slot.get("slot_id"))
            if sid in bindings:
                target = id_map.get(str(slot.get("widget_id")))
                for widget in widgets_in:
                    if widget["id"] == target:
                        self._set_path(widget, str(slot["path"]), bindings[sid])
        if views_in is None:
            views = ws.get("views") or []
            if not views:
                raise validation("library_install_target_missing", "Workspace has no view to receive the widget")
            view = _find_view(ws, target_view_id) if target_view_id else views[0]
            if view is None:
                raise validation("library_install_target_missing", f"View {target_view_id!r} not found")
            view.setdefault("widgets", []).append(widgets_in[0])
            view["widgetCount"] = len(view["widgets"])
            errors = _validate_view(view, now=now, path="installedView")
            if errors:
                raise validation("library_schema_or_registry_incompatible", "; ".join(errors[:5]))
        else:
            order = max([int(v.get("order") or 0) for v in ws.get("views") or []], default=0)
            for view in views_in:
                new_id = f"{view['id']}_lib_{suffix}"
                while new_id in existing_view_ids:
                    new_id += "x"
                view["id"] = new_id
                order += 1
                view["order"] = order
                view["widgetCount"] = len(view.get("widgets") or [])
                errors = _validate_view(view, now=now, path=f"installedViews[{new_id}]")
                if errors:
                    raise validation("library_schema_or_registry_incompatible", "; ".join(errors[:5]))
                ws.setdefault("views", []).append(view)
                installed_views.append(new_id)
        return ws, installed_views, installed_widgets

    @staticmethod
    def _remove_installed(workspace: Dict[str, Any], ins: Dict[str, Any]) -> Dict[str, Any]:
        ws = copy.deepcopy(workspace)
        view_ids, widget_ids = set(ins["installed_view_ids"]), set(ins["installed_widget_ids"])
        ws["views"] = [v for v in ws.get("views") or [] if v.get("id") not in view_ids]
        for view in ws["views"]:
            view["widgets"] = [w for w in view.get("widgets") or [] if w.get("id") not in widget_ids]
            view["widgetCount"] = len(view["widgets"])
        if ws.get("views") and ws.get("activeViewId") not in [v["id"] for v in ws["views"]]:
            ws["activeViewId"] = ws["views"][0]["id"]
        return ws

    def _load_workspace(self, workspace_id: str, identity: Any) -> Dict[str, Any]:
        workspace, _scope = self.trs.load_workspace_for_identity(workspace_id=workspace_id, identity=identity)
        return workspace

    def _preview_row(self, caller: Dict[str, Any], *, kind: str, release_id: str, workspace: Dict[str, Any],
                     now: str, **extra: Any) -> Dict[str, Any]:
        return {
            "preview_id": _short("libprev"), "tenant_id": caller["tenant_id"], "user_id": caller["user_id"], "kind": kind,
            "release_id": release_id, "workspace_id": workspace["id"], "base_workspace_etag": self._etag_of(workspace),
            "status": "preview", "created_at": now, **extra,
        }

    def preview_installation(self, body: Dict[str, Any], identity: Any, idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        workspace = self._load_workspace(str(body.get("workspaceId") or ""), identity)
        idem = self._idem(idempotency_key, op="library.install.preview", resource=str(body.get("releaseId")), method="POST",
                          path="/bff/agora/library/installations/preview", if_match=None, body=body)

        def fn(tx: Any) -> LibraryOpResult:
            now = self._now()
            rel = self._check_installable(tx, str(body.get("releaseId") or ""), caller, ack=bool(body.get("acknowledgeDeprecation")))
            rev = tx.revisions[rel["revision_id"]]
            bindings = self._bind_slots(rev.get("parameter_slots") or [], body.get("parameterBindings") or {})
            raw_desel = body.get("deselectedOptionalWidgetIds") or []
            if not isinstance(raw_desel, list) or not all(isinstance(x, str) for x in raw_desel):
                raise validation("library_slot_invalid", "deselectedOptionalWidgetIds must be a list of strings")
            known_widgets = {c["widget_slot_id"] for c in rel["dependency_lock"].get("constituent_widgets", [])}
            if set(raw_desel) - known_widgets:
                raise validation("library_slot_invalid", "deselectedOptionalWidgetIds contains unknown widgets")
            deselected = set(raw_desel)
            if deselected and known_widgets <= deselected:
                raise validation("library_slot_invalid", "At least one widget must remain selected")
            if deselected and rel["dependency_lock"]["content"]["canonical_schema_id"] != TEMPLATE_SCHEMA_ID:
                raise validation("library_slot_invalid", "A single widget release has no optional widgets to deselect")
            missing = self._missing_source_widgets(caller, rel["dependency_lock"], deselected)
            can_activate = not missing
            draft_id = None
            if not can_activate and body.get("saveUnavailableDraft"):
                draft_id = self._save_unavailable_draft(tx, caller, rel, rev, missing, now)
            row = self._preview_row(
                caller, kind="install", release_id=rel["release_id"], workspace=workspace, now=now,
                bindings=bindings, target_view_id=body.get("targetViewId"), can_activate=can_activate,
                deselected_widget_ids=sorted(deselected),
                resolved_sources=sorted({d["data_source_id"] for d in rel["dependency_lock"].get("data_requirements", [])}),
                installation_id=None)
            self._put_preview(tx, row, now)
            out = {"previewId": row["preview_id"], "releaseId": rel["release_id"], "canActivate": can_activate,
                   "missingDependencies": missing, "baseWorkspaceEtag": row["base_workspace_etag"],
                   "acceptanceMode": "replace", "recipientBindings": {"slots": bindings, "resolvedSources": row["resolved_sources"]},
                   "sourceKind": "library_install", "savedDraftAssetId": draft_id}
            return LibraryOpResult(status=201, etag=row["base_workspace_etag"], body=out, ref={"previewId": row["preview_id"]},
                                   audit={"asset_id": rel["asset_id"], "release_id": rel["release_id"],
                                          "workspace_id": workspace["id"], "summary": {"canActivate": can_activate}})

        return self._commit(caller, op="library.install.preview", op_type="install_preview", idem=idem, fn=fn,
                            payload_write=bool(body.get("saveUnavailableDraft")), metadata_bytes=json_bytes(body),
                            workspace_scope=True)

    def _save_unavailable_draft(self, tx: Any, caller: Dict[str, Any], rel: Dict[str, Any], rev: Dict[str, Any],
                                missing: List[Dict[str, Any]], now: str) -> str:
        """Recipient-owned private draft (origin 'copied'); never an active installation."""
        return self._save_copied_draft(tx, caller, rel, rev, rev["canonical_payload"], now,
                                       import_report={"missingDependencies": missing, "unavailableSources": []})

    def _save_copied_draft(self, tx: Any, caller: Dict[str, Any], rel: Dict[str, Any], rev: Dict[str, Any],
                           payload: Dict[str, Any], now: str, *, import_report: Dict[str, Any]) -> str:
        if self._user_asset_count(tx, caller) >= B.LIBRARY_MAX_ASSETS_PER_USER:
            raise quota_error("library_quota_reached", "Saved asset limit (50 per user) reached")
        src = tx.assets[rel["asset_id"]]
        asset_id = _short("liba")
        meta = {"title": rel["listing_title"], "description": rel["listing_summary"], "categories": list(rel["categories"]),
                "tags": list(rel["tags"])}
        asset = {
            "asset_id": asset_id, "tenant_id": caller["tenant_id"], "owner_user_id": caller["user_id"],
            "asset_kind": src["asset_kind"], "visibility": "private", "status": "draft", **meta,
            "current_draft_revision_id": None, "latest_release_id": None, "latest_release_number": 0,
            "sensitivity": rev["sensitivity"], "can_export": False, "origin_type": "copied", "origin_ref": rel["release_id"],
            "attribution_verified": True, "metadata_bytes": json_bytes(meta), "created_at": now, "updated_at": now,
            "deleted_at": None, "etag_rev": 1, "import_report": import_report,
        }
        tx.assets[asset_id] = asset
        draft = self._new_revision(tx, caller, asset, kind=src["asset_kind"], payload=payload,
                                   revision_kind="private_draft", sensitivity=rev["sensitivity"],
                                   slots=rev["parameter_slots"], now=now, can_export=False)
        asset["current_draft_revision_id"] = draft["revision_id"]
        asset["etag"] = self._asset_etag(asset)
        self._reindex_asset(tx, asset, now)
        return asset_id

    def _apply_ws(self, caller: Dict[str, Any], *, op: str, op_type: str, identity: Any, key: Optional[str],
                  if_match: Optional[str], body: Dict[str, Any], resource: str, path: str, workspace_id: str,
                  build: Callable[[Any, Dict[str, Any]], Dict[str, Any]]) -> AtomicCommitResult:
        idem = self._idem(key, op=op, resource=resource, method="POST", path=path, if_match=if_match, body=body)
        try:
            return self.store.commit_library_workspace_operation(
                tenant_id=caller["tenant_id"], user_id=caller["user_id"], operation_id=op, operation_type=op_type,
                now=self._now(), correlation_id=_short("corr"), idempotency=idem, workspace_id=workspace_id,
                expected_etag=if_match, etag_of=lambda ws: self._etag_of(ws), build_fn=build)
        except IdempotencyPayloadMismatchError as exc:
            raise LibraryError(409, "IDEMPOTENCY_CONFLICT", "idempotency_payload_mismatch",
                               "Idempotency-Key was already used with a different request",
                               details={"operation_id": exc.operation_id})
        except WorkspaceCasConflictError as exc:
            if exc.reason == "workspace_not_found":
                raise not_found("workspace")
            raise LibraryError(412, "PRECONDITION_FAILED", exc.reason, "Workspace changed after the client snapshot",
                               retryable=True, details={"current_etag": exc.current_etag, "current_version": exc.current_version})

    @staticmethod
    def _etag_of(ws: Dict[str, Any]) -> str:
        from .service import _normalized_workspace_etag
        return _normalized_workspace_etag(ws)

    def _require_ws_if_match(self, if_match: Optional[str]) -> None:
        supplied = str(if_match or "").strip()
        if not supplied:
            raise LibraryError(428, "PRECONDITION_FAILED", "missing_if_match", "If-Match header is required")
        if supplied == "*":
            raise LibraryError(412, "PRECONDITION_FAILED", "wildcard_if_match_not_allowed", "Wildcard If-Match is not allowed")

    def _new_installation(self, tx: Any, caller: Dict[str, Any], rel: Dict[str, Any], rev: Dict[str, Any], *, workspace_id: str,
                          version_id: str, bindings: Dict[str, Any], views: List[str], widgets: List[str],
                          previous: Optional[str], source: str, now: str,
                          deselected: Optional[List[str]] = None) -> Dict[str, Any]:
        active = [i for i in tx.installations.values() if i["tenant_id"] == caller["tenant_id"]
                  and i["recipient_user_id"] == caller["user_id"] and i["status"] in ("active", "revoked_blocked")]
        if len(active) >= B.LIBRARY_MAX_ACTIVE_INSTALLATIONS_PER_USER and previous is None:
            raise quota_error("library_quota_reached", "Active installation limit (200 per user) reached")
        row = {
            "installation_id": _short("libins"), "tenant_id": caller["tenant_id"], "recipient_user_id": caller["user_id"],
            "workspace_id": workspace_id, "workspace_version_id": version_id, "asset_id": rel["asset_id"],
            "release_id": rel["release_id"], "installed_revision_id": rel["revision_id"],
            "asset_kind": tx.assets[rel["asset_id"]]["asset_kind"], "pinned_release_number": rel["release_number"],
            "pinned_release_version": rel["release_version"], "dependency_lock": copy.deepcopy(rel["dependency_lock"]),
            "recipient_bindings": {"slots": bindings, "deselectedWidgetIds": list(deselected or [])}, "installed_view_ids": views, "installed_widget_ids": widgets,
            "status": "active", "previous_installation_id": previous, "source_proposal_id": source,
            "installed_at": now, "updated_at": now, "uninstalled_at": None,
        }
        row["record_bytes"] = json_bytes(row)
        tx.installations[row["installation_id"]] = row
        return row

    def apply_installation(self, body: Dict[str, Any], identity: Any, if_match: Optional[str],
                           idempotency_key: Optional[str] = None) -> AtomicCommitResult:
        caller = self._caller(identity)
        self._require_ws_if_match(if_match)
        preview_id = str(body.get("previewId") or "")

        def build(tx: Any, ws: Dict[str, Any]) -> Dict[str, Any]:
            now = self._now()
            prev = tx.previews.get(preview_id)
            if prev is None or prev["tenant_id"] != caller["tenant_id"] or prev["user_id"] != caller["user_id"] or prev["kind"] != "install":
                raise not_found("install preview")
            if prev["status"] != "preview" or not self._preview_live(prev, now):
                raise conflict("library_preview_consumed", "This install preview was already applied or expired")
            if prev["workspace_id"] != ws["id"]:
                raise validation("library_install_target_missing", "Preview belongs to a different workspace")
            if not prev.get("can_activate"):
                raise LibraryError(422, "BUSINESS_RULE_VIOLATION", "library_source_entitlement_missing",
                                   "Required data sources are not available; save a draft instead")
            rel = self._check_installable(tx, prev["release_id"], caller,
                                          ack=bool(body.get("acknowledgeDeprecation") or prev.get("ack")))
            rev = tx.revisions[rel["revision_id"]]
            desel = set(prev.get("deselected_widget_ids") or [])
            self._assert_entitled(caller, rel["dependency_lock"], desel)
            new_ws, views, widgets = self._materialize(ws, rel, rev, prev["bindings"], target_view_id=prev.get("target_view_id"),
                                                       now=now, exclude=desel)
            new_ws = _touch_workspace(new_ws, now=now, generated_by="user_modified")
            if desel:
                # Doc 06 §5 / SD freeze §3.4: a partial selection is a recipient-owned copy, never a pin of the original release.
                payload = copy.deepcopy(rev["canonical_payload"])
                for v in payload.get("views") or []:
                    v["widgets"] = [w for w in v.get("widgets") or [] if str(w.get("id")) not in desel]
                draft_id = self._save_copied_draft(tx, caller, rel, rev, payload, now,
                                                   import_report={"missingDependencies": [], "unavailableSources": [],
                                                                  "deselectedWidgetIds": sorted(desel)})
                ins = {"installation_id": None, "asset_id": draft_id}
                prev["status"] = "applied"
                return {
                    "workspace": new_ws,
                    "version_kwargs": {"created_at": now, "change_summary": f"copied Library release {rel['release_version']} (partial selection)",
                                       "generated_by": "user_modified", "changed_by": caller["user_id"],
                                       "reason": "library install", "affected_views": views, "affected_widgets": widgets},
                    "decision_entry": {"proposalId": preview_id, "proposalKind": "library_install", "workspaceId": ws["id"],
                                       "strategyId": ws.get("strategyId"), "strategyVersion": ws.get("strategyVersion"),
                                       "trigger": "library_install", "proposer": "library", "decidedBy": caller["user_id"],
                                       "decidedAt": now, "status": "accepted", "reason": "library install (copy)",
                                       "changeSummary": f"copied {rel['listing_title']}", "effectEvaluation": "not_evaluated",
                                       "rollbackAvailable": False},
                    "audit": {"asset_id": rel["asset_id"], "release_id": rel["release_id"], "installation_id": None,
                              "summary": {"kind": "install_copy", "draftAssetId": draft_id}},
                    "body": {"installationId": None, "draftAssetId": draft_id, "mode": "copied"},
                    "ref": {"assetId": draft_id}, "installation": None,
                }
            ins = self._new_installation(tx, caller, rel, rev, workspace_id=ws["id"],
                                         version_id=f"trdv_{ws['id']}_v{new_ws['dashboardVersion']}", bindings=prev["bindings"],
                                         views=views, widgets=widgets, previous=None, source=preview_id, now=now,
                                         deselected=sorted(desel))
            prev["status"] = "applied"
            return {
                "workspace": new_ws,
                "version_kwargs": {"created_at": now, "change_summary": f"installed Library release {rel['release_version']}",
                                   "generated_by": "user_modified", "changed_by": caller["user_id"],
                                   "reason": "library install", "affected_views": views, "affected_widgets": widgets},
                "decision_entry": {"proposalId": preview_id, "proposalKind": "library_install", "workspaceId": ws["id"],
                                   "strategyId": ws.get("strategyId"), "strategyVersion": ws.get("strategyVersion"),
                                   "trigger": "library_install", "proposer": "library", "decidedBy": caller["user_id"],
                                   "decidedAt": now, "status": "accepted", "reason": "library install",
                                   "changeSummary": f"installed {rel['listing_title']}", "effectEvaluation": "not_evaluated",
                                   "rollbackAvailable": True},
                "audit": {"asset_id": rel["asset_id"], "release_id": rel["release_id"], "installation_id": ins["installation_id"],
                          "summary": {"kind": "install"}},
                "body": {"installationId": ins["installation_id"]}, "ref": {"installationId": ins["installation_id"]},
                "installation": self._installation_view(ins),
            }

        workspace_id = self._preview_workspace(preview_id, caller)
        return self._apply_ws(caller, op="library.install.apply", op_type="install_apply", identity=identity,
                              key=idempotency_key, if_match=if_match, body=body, resource=preview_id,
                              path="/bff/agora/library/installations/apply", workspace_id=workspace_id, build=build)

    def to_bff_error(self, exc: LibraryError) -> Exception:
        """Map a Library error onto the shared BFF error envelope (SD freeze §3.6)."""
        code_enum = self.trs._error_code_enum()
        code = {c.name: c for c in code_enum}.get(exc.error_code, exc.error_code) if hasattr(code_enum, "__iter__") else exc.error_code
        return self.trs.bff_error(
            exc.status, code, exc.message, exc.detail_type,
            details_extra={"retryable": exc.retryable, **exc.details},
        )

    def workspace_for_receipt(self, body: Dict[str, Any], identity: Any) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        """Replay of a Workspace commit: exact immutable snapshot from the receipt, after re-checking the caller's access."""
        self.trs.load_workspace_for_identity(workspace_id=str(body.get("workspaceId")), identity=identity)  # 404 if no access
        workspace = body.get("workspace")
        if not isinstance(workspace, dict):
            raise LibraryError(409, "RESOURCE_CONFLICT", "library_replay_snapshot_missing",
                               "Idempotent receipt has no immutable response snapshot")
        return copy.deepcopy(workspace), copy.deepcopy(body.get("version"))

    def _preview_workspace(self, preview_id: str, caller: Dict[str, Any]) -> str:
        def run(tx: Any) -> Optional[str]:
            prev = tx.previews.get(preview_id)
            if prev is None or prev["tenant_id"] != caller["tenant_id"] or prev["user_id"] != caller["user_id"]:
                return None
            return prev["workspace_id"]
        found = self.store.library_read(run, tenant_id=caller["tenant_id"], workspace_scope=True)
        if not found:
            raise not_found("install preview")
        return found

    # ----- reads -----------------------------------------------------

    def _own_installation(self, tx: Any, installation_id: str, caller: Dict[str, Any]) -> Dict[str, Any]:
        ins = tx.installations.get(installation_id)
        if ins is None or ins["tenant_id"] != caller["tenant_id"] or ins["recipient_user_id"] != caller["user_id"]:
            raise not_found("installation")
        return ins

    def _installation_with_update(self, tx: Any, ins: Dict[str, Any], caller: Dict[str, Any]) -> Dict[str, Any]:
        view = self._installation_view(ins)
        rel = tx.releases.get(ins["release_id"])
        newer = self._newer_release(tx, rel, caller) if rel else None
        view["updateAvailable"] = None
        if newer is not None:
            old_lock, new_lock = rel["dependency_lock"], newer["dependency_lock"]
            src = lambda lock: {d["data_source_id"] for d in lock.get("data_requirements", [])}
            ren = lambda lock: {d["renderer_mode"] for d in lock.get("widget_definitions", [])}
            view["updateAvailable"] = {
                "newerReleaseId": newer["release_id"], "newerReleaseVersion": newer["release_version"],
                "compatibilityClass": newer["compatibility_class"],
                "dataDelta": {"added": sorted(src(new_lock) - src(old_lock)), "removed": sorted(src(old_lock) - src(new_lock))},
                "rendererDelta": {"added": sorted(ren(new_lock) - ren(old_lock)), "removed": sorted(ren(old_lock) - ren(new_lock))},
                "factorRuleDelta": {"added": [r["rule_ref"] for r in new_lock.get("factor_rules", [])
                                              if r not in old_lock.get("factor_rules", [])], "removed": []},
            }
        return view

    def list_installations(self, identity: Any) -> List[Dict[str, Any]]:
        caller = self._caller(identity)

        def run(tx: Any) -> List[Dict[str, Any]]:
            rows = [i for i in tx.installations.values()
                    if i["tenant_id"] == caller["tenant_id"] and i["recipient_user_id"] == caller["user_id"]]
            rows.sort(key=lambda i: i["updated_at"], reverse=True)
            return [self._installation_with_update(tx, i, caller) for i in rows]

        return self.store.library_read(run, tenant_id=caller["tenant_id"])

    def get_installation(self, installation_id: str, identity: Any) -> Dict[str, Any]:
        caller = self._caller(identity)
        return self.store.library_read(
            lambda tx: self._installation_with_update(tx, self._own_installation(tx, installation_id, caller), caller), tenant_id=caller["tenant_id"])

    # ----- upgrade / rollback / uninstall ----------------------------

    def _lifecycle_preview(self, installation_id: str, body: Dict[str, Any], identity: Any, key: Optional[str], *, kind: str) -> AtomicCommitResult:
        caller = self._caller(identity)
        pre = self.store.library_read(lambda tx: dict(self._own_installation(tx, installation_id, caller)), tenant_id=caller["tenant_id"])
        ws = self._load_workspace(pre["workspace_id"], identity)  # load outside the library-only commit (Postgres)
        idem = self._idem(key, op=f"library.install.{kind}_preview", resource=installation_id, method="POST",
                          path=f"/bff/agora/library/installations/{installation_id}/{kind}-preview", if_match=None, body=body)

        def fn(tx: Any) -> LibraryOpResult:
            now = self._now()
            ins = self._own_installation(tx, installation_id, caller)
            if ins["workspace_id"] != ws["id"]:
                raise conflict("library_installation_state_invalid", "Installation workspace changed; retry")
            if kind == "uninstall":
                if ins["status"] not in ("active", "revoked_blocked"):
                    raise conflict("library_installation_state_invalid", f"Installation is {ins['status']}")
                target_release = ins["release_id"]
                detail = {"removesViews": list(ins["installed_view_ids"]), "removesWidgets": list(ins["installed_widget_ids"])}
            elif kind == "upgrade":
                if ins["status"] not in ("active", "revoked_blocked"):
                    raise conflict("library_installation_state_invalid", f"Installation is {ins['status']}")
                target_release = str(body.get("targetReleaseId") or "")
                if not target_release:
                    cur = tx.releases.get(ins["release_id"])
                    newer = self._newer_release(tx, cur, caller) if cur else None
                    if newer is None:
                        raise conflict("library_no_upgrade_available", "No newer eligible release")
                    target_release = newer["release_id"]
                trel = self._check_installable(tx, target_release, caller, ack=bool(body.get("acknowledgeDeprecation")))
                self._assert_entitled(caller, trel["dependency_lock"], set(ins["recipient_bindings"].get("deselectedWidgetIds") or []))
                if trel["asset_id"] != ins["asset_id"] or trel["release_number"] <= ins["pinned_release_number"]:
                    raise validation("library_upgrade_target_invalid", "Target must be a newer release of the same asset")
                detail = {"fromVersion": ins["pinned_release_version"], "toVersion": trel["release_version"],
                          "compatibilityClass": trel["compatibility_class"]}
            else:  # rollback
                prev = tx.installations.get(ins.get("previous_installation_id") or "")
                if prev is None or ins["status"] != "active":
                    raise conflict("library_no_rollback_target", "No previous installation to roll back to")
                prel = tx.releases.get(prev["release_id"])
                if prel is None or prel["publication_state"] == "revoked":
                    raise conflict("library_release_revoked", "The rollback target release was revoked")
                if self._release_permission(tx, prel, caller) < PERM_RANK["install"]:
                    raise not_found("library release")
                _e, _cs, _v = self._registry(prel["dependency_lock"]["registry"]["registry_version"])
                if prel["dependency_lock"]["registry"]["registry_checksum"] != _cs:
                    raise validation("library_schema_or_registry_incompatible", "Registry checksum drift; rollback blocked")
                self._assert_entitled(caller, prel["dependency_lock"], set(prev["recipient_bindings"].get("deselectedWidgetIds") or []))
                target_release = prel["release_id"]
                detail = {"toInstallationId": prev["installation_id"], "toVersion": prev["pinned_release_version"]}
            row = self._preview_row(caller, kind=kind, release_id=target_release, workspace=ws, now=now,
                                    installation_id=installation_id, bindings=ins["recipient_bindings"].get("slots", {}),
                                    target_view_id=None, can_activate=True, ack=bool(body.get("acknowledgeDeprecation")),
                                    deselected_widget_ids=list(ins["recipient_bindings"].get("deselectedWidgetIds") or []))
            self._put_preview(tx, row, now)
            out = {"previewId": row["preview_id"], "installationId": installation_id, "kind": kind,
                   "baseWorkspaceEtag": row["base_workspace_etag"], "canActivate": True, **detail}
            return LibraryOpResult(status=201, etag=row["base_workspace_etag"], body=out, ref={"previewId": row["preview_id"]},
                                   audit={"asset_id": ins["asset_id"], "installation_id": installation_id,
                                          "workspace_id": ws["id"], "summary": {"kind": kind}})

        return self._commit(caller, op=f"library.install.{kind}_preview", op_type=f"{kind}_preview", idem=idem, fn=fn,
                            workspace_scope=True)

    def preview_upgrade(self, installation_id, body, identity, key=None):
        return self._lifecycle_preview(installation_id, body or {}, identity, key, kind="upgrade")

    def preview_rollback(self, installation_id, body, identity, key=None):
        return self._lifecycle_preview(installation_id, body or {}, identity, key, kind="rollback")

    def preview_uninstall(self, installation_id, body, identity, key=None):
        return self._lifecycle_preview(installation_id, body or {}, identity, key, kind="uninstall")

    def _lifecycle_apply(self, installation_id: str, body: Dict[str, Any], identity: Any, if_match: Optional[str],
                         key: Optional[str], *, kind: str) -> AtomicCommitResult:
        caller = self._caller(identity)
        self._require_ws_if_match(if_match)
        preview_id = str(body.get("previewId") or "")

        def build(tx: Any, ws: Dict[str, Any]) -> Dict[str, Any]:
            now = self._now()
            prev = tx.previews.get(preview_id)
            if (prev is None or prev["tenant_id"] != caller["tenant_id"] or prev["user_id"] != caller["user_id"]
                    or prev["kind"] != kind or prev["installation_id"] != installation_id):
                raise not_found("install preview")
            if prev["status"] != "preview" or not self._preview_live(prev, now):
                raise conflict("library_preview_consumed", "This preview was already applied or expired")
            ins = self._own_installation(tx, installation_id, caller)
            audit: Dict[str, Any] = {"asset_id": ins["asset_id"], "installation_id": installation_id, "summary": {"kind": kind}}
            if kind == "uninstall":
                if ins["status"] not in ("active", "revoked_blocked"):
                    raise conflict("library_installation_state_invalid", f"Installation is {ins['status']}")
                new_ws = _touch_workspace(self._remove_installed(ws, ins), now=now)
                ins.update(status="uninstalled", uninstalled_at=now, updated_at=now)
                summary, views, widgets, current = "uninstalled Library installation", ins["installed_view_ids"], ins["installed_widget_ids"], ins
                rollback_of = None
            elif kind == "upgrade":
                if ins["status"] not in ("active", "revoked_blocked"):
                    raise conflict("library_installation_state_invalid", f"Installation is {ins['status']}")
                rel = self._check_installable(tx, prev["release_id"], caller, ack=bool(body.get("acknowledgeDeprecation") or prev.get("ack")))
                rev = tx.revisions[rel["revision_id"]]
                desel = set(prev.get("deselected_widget_ids") or [])
                self._assert_entitled(caller, rel["dependency_lock"], desel)
                base = self._remove_installed(ws, ins)
                new_ws, views, widgets = self._materialize(base, rel, rev, prev["bindings"], target_view_id=None, now=now,
                                                           exclude=desel)
                new_ws = _touch_workspace(new_ws, now=now)
                ins.update(status="upgraded", updated_at=now)  # prior pin is never mutated in place beyond its state
                current = self._new_installation(tx, caller, rel, rev, workspace_id=ws["id"],
                                                 version_id=f"trdv_{ws['id']}_v{new_ws['dashboardVersion']}",
                                                 bindings=prev["bindings"], views=views, widgets=widgets,
                                                 previous=installation_id, source=preview_id, now=now,
                                                 deselected=sorted(desel))
                summary, rollback_of = f"upgraded Library release to {rel['release_version']}", None
                audit["release_id"] = rel["release_id"]
            else:  # rollback -> restore the workspace version recorded by the previous installation
                old = tx.installations.get(ins.get("previous_installation_id") or "")
                if old is None or ins["status"] != "active":
                    raise conflict("library_no_rollback_target", "No previous installation to roll back to")
                orel = tx.releases.get(old["release_id"])
                if orel is None or orel["publication_state"] == "revoked":
                    raise conflict("library_release_revoked", "The rollback target release was revoked")
                if self._release_permission(tx, orel, caller) < PERM_RANK["install"]:
                    raise not_found("library release")
                _e, checksum, _v = self._registry(orel["dependency_lock"]["registry"]["registry_version"])
                if orel["dependency_lock"]["registry"]["registry_checksum"] != checksum:
                    raise validation("library_schema_or_registry_incompatible", "Registry checksum drift; rollback blocked")
                self._assert_entitled(caller, orel["dependency_lock"],
                                      set(old["recipient_bindings"].get("deselectedWidgetIds") or []))
                version = self.store.get_workspace_version_record(
                    ws["id"], old["workspace_version_id"], tenant_id=caller["tenant_id"], user_id=caller["user_id"])
                if version is None:
                    raise conflict("library_no_rollback_target", "The previous workspace version is no longer available")
                new_ws = _touch_workspace({**ws, "views": copy.deepcopy(version.get("views") or [])}, now=now)
                ids = [v["id"] for v in new_ws["views"]]
                if ids and new_ws.get("activeViewId") not in ids:
                    new_ws["activeViewId"] = ids[0]
                ins.update(status="rolled_back", updated_at=now)
                old.update(status="active", updated_at=now, workspace_version_id=f"trdv_{ws['id']}_v{new_ws['dashboardVersion']}")
                summary, views, widgets, current = "rolled back Library installation", old["installed_view_ids"], old["installed_widget_ids"], old
                rollback_of = version["id"]
            prev["status"] = "applied"
            audit["installation_id"] = current["installation_id"]
            return {
                "workspace": new_ws,
                "version_kwargs": {"created_at": now, "change_summary": summary, "generated_by": "user_modified",
                                   "changed_by": caller["user_id"], "reason": f"library {kind}", "affected_views": list(views),
                                   "affected_widgets": list(widgets), "rollback_of_version_id": rollback_of},
                "decision_entry": {"proposalId": preview_id, "proposalKind": f"library_{kind}", "workspaceId": ws["id"],
                                   "strategyId": ws.get("strategyId"), "strategyVersion": ws.get("strategyVersion"),
                                   "trigger": f"library_{kind}", "proposer": "library", "decidedBy": caller["user_id"],
                                   "decidedAt": now, "status": "accepted", "reason": f"library {kind}",
                                   "changeSummary": summary, "effectEvaluation": "not_evaluated", "rollbackAvailable": True},
                "audit": audit, "body": {"installationId": current["installation_id"]},
                "ref": {"installationId": current["installation_id"]}, "installation": self._installation_view(current),
            }

        workspace_id = self._preview_workspace(preview_id, caller)
        return self._apply_ws(caller, op=f"library.install.{kind}_apply", op_type=f"{kind}_apply", identity=identity, key=key,
                              if_match=if_match, body=body, resource=installation_id,
                              path=f"/bff/agora/library/installations/{installation_id}/{kind}-apply",
                              workspace_id=workspace_id, build=build)

    def apply_upgrade(self, installation_id, body, identity, if_match, key=None):
        return self._lifecycle_apply(installation_id, body or {}, identity, if_match, key, kind="upgrade")

    def apply_rollback(self, installation_id, body, identity, if_match, key=None):
        return self._lifecycle_apply(installation_id, body or {}, identity, if_match, key, kind="rollback")

    def apply_uninstall(self, installation_id, body, identity, if_match, key=None):
        return self._lifecycle_apply(installation_id, body or {}, identity, if_match, key, kind="uninstall")
