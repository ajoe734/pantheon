"""Workspace atomic CAS, shared idempotency, canonical LibraryPreviewView, and memory test double.

Atomicity model (SD_FREEZE_LIBRARY_PERSISTENCE v2.3 §1.1 / §1.5):

* ``TradingRoomStore`` (in-memory test double) runs every commit inside ``_atomic()``: an
  ``RLock`` plus a copy-on-write snapshot restored on any exception, and holds the in-memory
  dicts read/written by :class:`MemoryLibraryRepository`.
* ``PostgresTradingRoomStore`` persists **only** Workspace / decision / intent / proposal state
  (``trading-room-v1``) plus single-key SQL idempotency receipts (``library_pg.py``).  All Library
  domain tables are owned directly by :class:`PostgresLibraryRepository` in the same ambient UoW;
  whole-tenant ``_lib_*`` hydration and ``library_commit`` / ``library_read`` closures are retired.
"""
from __future__ import annotations

import copy
import hashlib
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from . import library_budgets as B
from .library_models import (
    WORKSPACE_NONE_ETAG,
    AtomicCommitResult,
    IdempotencyContext,
    IdempotencyPayloadMismatchError,
    LibraryError,
    WorkspaceCasConflictError,
    canonical_json,
    json_bytes,
    quota_error,
    validation,
)
from .library_pg import INLINE_RECEIPT_BODY_BYTES, replay_descriptor

PREVIEW_SOURCE_KIND = "library_install"
_PREVIEW_STATUS = {"preview": "preview", "applied": "accepted", "consumed": "accepted", "expired": "cancelled"}
_PROPOSAL_STATUS_VALUES = frozenset({"generating", "preview", "accepted", "cancelled", "superseded"})
_AVAILABILITY_STATUS_VALUES = frozenset({"full", "partial", "missing"})
_PERSONALIZATION_STATUS_VALUES = frozenset({"applied", "not_applied"})
_SHARED_VIEWS_KEY = "_viewsRef"


def json_exact_equal(a: Any, b: Any) -> bool:
    """Strict-type recursive JSON equality (never conflates 1/True, 0/False, or 1/1.0)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if a.keys() != b.keys():
            return False
        return all(json_exact_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        if len(a) != len(b):
            return False
        return all(json_exact_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, float):
        return a == b and str(a) == str(b)
    return a == b


def json_obj_diff(target: Dict[str, Any], base: Dict[str, Any]) -> Dict[str, Any]:
    """Compute a lossless dict diff such that ``json_obj_patch(base, diff) == target``."""
    removed = sorted(k for k in base if k not in target)
    set_map: Dict[str, Any] = {}
    sub: Dict[str, Any] = {}
    for k, v in target.items():
        if k in base:
            if json_exact_equal(v, base[k]):
                continue
            if isinstance(v, dict) and isinstance(base[k], dict):
                sub[k] = json_obj_diff(v, base[k])
            else:
                set_map[k] = copy.deepcopy(v)
        else:
            set_map[k] = copy.deepcopy(v)
    diff: Dict[str, Any] = {}
    if set_map:
        diff["set"] = set_map
    if sub:
        diff["sub"] = sub
    if removed:
        diff["removed"] = removed
    return diff


def json_obj_patch(base: Dict[str, Any], diff: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Apply a diff produced by :func:`json_obj_diff`; return ``None`` if malformed."""
    if not isinstance(base, dict) or not isinstance(diff, dict):
        return None
    if not set(diff.keys()).issubset({"set", "sub", "removed"}):
        return None
    out = copy.deepcopy(base)
    if "removed" in diff:
        removed = diff["removed"]
        if not isinstance(removed, list) or any(not isinstance(k, str) for k in removed):
            return None
        for k in removed:
            out.pop(k, None)
    if "sub" in diff:
        sub = diff["sub"]
        if not isinstance(sub, dict):
            return None
        for k, child_diff in sub.items():
            if not isinstance(k, str) or not isinstance(out.get(k), dict):
                return None
            patched = json_obj_patch(out[k], child_diff)
            if patched is None:
                return None
            out[k] = patched
    if "set" in diff:
        set_map = diff["set"]
        if not isinstance(set_map, dict):
            return None
        for k, v in set_map.items():
            if not isinstance(k, str):
                return None
            out[k] = copy.deepcopy(v)
    return out


def compact_version_snapshot(version: Dict[str, Any], workspace: Dict[str, Any]) -> Dict[str, Any]:
    """Deduplicate identical ``views`` against ``workspaceSnapshot`` while freezing all other fields."""
    snap = copy.deepcopy(version)
    ws_views = workspace.get("views")
    if isinstance(ws_views, list) and json_exact_equal(snap.get("views"), ws_views):
        snap.pop("views", None)
        snap[_SHARED_VIEWS_KEY] = "workspace"
    return snap


def hydrate_version_snapshot(raw: Dict[str, Any], workspace: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Reconstruct an exact version snapshot from a compacted snapshot and ``workspaceSnapshot``."""
    if not isinstance(raw, dict):
        return None
    snap = copy.deepcopy(raw)
    ref = snap.pop(_SHARED_VIEWS_KEY, None)
    if ref is not None:
        ws_views = workspace.get("views")
        if ref != "workspace" or not isinstance(ws_views, list):
            return None
        snap["views"] = copy.deepcopy(ws_views)
    return snap


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm(ts: str) -> str:
    """Normalize any ISO timestamp to second-precision UTC ``Z`` form."""
    parsed = _parse(ts)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return _iso(parsed)


def is_library_preview_record(rec: Dict[str, Any]) -> bool:
    return (rec.get("proposal") or {}).get("sourceKind") == PREVIEW_SOURCE_KIND


def validate_library_preview_proposal(
    proposal: Dict[str, Any],
    *,
    now: str,
    registry_version: Optional[str] = None,
    require_views: bool = True,
) -> List[str]:
    """Validate a Library preview envelope against canonical versioned TradingRoomWorkspaceProposal rules."""
    from .routes.common import _DEFAULT_PROPOSAL_REGISTRY_VERSION, _validate_view

    errors: List[str] = []
    if not isinstance(proposal, dict):
        return ["proposal must be an object"]
    pid = str(proposal.get("proposalId") or "")
    if not pid.startswith("libprev_"):
        errors.append("proposalId must start with 'libprev_'")
    for field in ("strategyId", "strategyVersion", "generatedAt", "rationale", "workspaceId"):
        if not isinstance(proposal.get(field), str) or not proposal[field].strip():
            errors.append(f"{field} must be a non-empty string")
    if proposal.get("status") not in _PROPOSAL_STATUS_VALUES:
        errors.append(f"status must be one of {sorted(_PROPOSAL_STATUS_VALUES)}")
    if proposal.get("sourceKind") != PREVIEW_SOURCE_KIND:
        errors.append(f"sourceKind must be {PREVIEW_SOURCE_KIND!r}")
    warnings = proposal.get("warnings")
    if not isinstance(warnings, list) or any(not isinstance(w, str) for w in warnings):
        errors.append("warnings must be a list of strings")
    # DataAvailabilitySummary
    da = proposal.get("dataAvailability")
    if not isinstance(da, dict) or da.get("status") not in _AVAILABILITY_STATUS_VALUES or not isinstance(da.get("sources"), list):
        errors.append("dataAvailability must match canonical DataAvailabilitySummary")
    else:
        for idx, src in enumerate(da["sources"]):
            if (
                not isinstance(src, dict)
                or not isinstance(src.get("dataSource"), str)
                or not src["dataSource"].strip()
                or src.get("status") not in _AVAILABILITY_STATUS_VALUES
            ):
                errors.append(f"dataAvailability.sources[{idx}] is invalid")
    # PersonalizationSummary
    pers = proposal.get("personalizationApplied")
    if (
        not isinstance(pers, dict)
        or pers.get("status") not in _PERSONALIZATION_STATUS_VALUES
        or not isinstance(pers.get("items"), list)
    ):
        errors.append("personalizationApplied must match canonical PersonalizationSummary")
    else:
        for idx, item in enumerate(pers["items"]):
            if not isinstance(item, dict) or not isinstance(item.get("key"), str) or not item["key"].strip() or "value" not in item:
                errors.append(f"personalizationApplied.items[{idx}] is invalid")
    # Canonical versioned TradingRoomViewSpec[] validation
    views = proposal.get("views")
    if not isinstance(views, list):
        errors.append("views must be an array")
    else:
        if require_views and not views:
            errors.append("views must contain at least one TradingRoomViewSpec")
        reg_ver = registry_version or _DEFAULT_PROPOSAL_REGISTRY_VERSION
        for idx, view in enumerate(views):
            errors.extend(_validate_view(view, now=now, path=f"views[{idx}]", require_data_availability=True))
            # Validate widget specs against the explicit pinned registry version when provided.
            if isinstance(view, dict) and registry_version:
                from .routes.common import _validate_widget
                for widx, widget in enumerate(view.get("widgets") or []):
                    w_errs = _validate_widget(
                        widget, now=now, path=f"views[{idx}].widgets[{widx}]",
                        require_data_availability=True, registry_version=reg_ver,
                    )
                    for err in w_errs:
                        if err not in errors:
                            errors.append(err)
    return errors


def build_library_preview_proposal_record(
    key: str,
    row: Dict[str, Any],
    *,
    workspace: Optional[Dict[str, Any]] = None,
    proposal_views: Optional[List[Dict[str, Any]]] = None,
    registry_version: Optional[str] = None,
    validate: bool = True,
) -> Dict[str, Any]:
    """Build and canonically validate a Workspace proposal envelope for a ``libprev_*`` Library preview."""
    from .routes.common import _DEFAULT_PROPOSAL_REGISTRY_VERSION, _normalize_views_legacy_data_availability

    created_at = str(row.get("created_at") or "2026-01-01T00:00:00Z")
    reg_ver = registry_version or row.get("registry_version") or _DEFAULT_PROPOSAL_REGISTRY_VERSION
    raw_views = proposal_views if proposal_views is not None else ((workspace or {}).get("views") or [])
    views = _normalize_views_legacy_data_availability(copy.deepcopy(raw_views))
    for view in views:
        if isinstance(view, dict):
            view.setdefault("dataAvailability", "full")
            view["widgetCount"] = len(view.get("widgets") or [])
            for widget in view.get("widgets") or []:
                if isinstance(widget, dict):
                    widget.setdefault("dataAvailability", "full")

    resolved_sources = [str(s) for s in (row.get("resolved_sources") or []) if str(s)]
    missing_sources = {str(s) for s in (row.get("missing_sources") or []) if str(s)}
    sources_summary = [
        {"dataSource": src, "status": "missing" if src in missing_sources else "full"}
        for src in resolved_sources
    ]
    can_activate = bool(row.get("can_activate", True))
    if not can_activate:
        da_status = "partial" if any(s["status"] == "full" for s in sources_summary) else "missing"
    elif missing_sources:
        da_status = "partial"
    else:
        da_status = "full"

    bindings = row.get("bindings") if isinstance(row.get("bindings"), dict) else {}
    pers_items = [{"key": str(k), "value": v} for k, v in sorted(bindings.items())]
    personalization = {"status": "applied" if pers_items else "not_applied", "items": pers_items}

    strategy_id = str((workspace or {}).get("strategyId") or f"library:{row.get('release_id')}")
    strategy_version = str((workspace or {}).get("strategyVersion") or "library")
    kind = str(row.get("kind") or "install")
    proposal: Dict[str, Any] = {
        "proposalId": key,
        "strategyId": strategy_id,
        "strategyVersion": strategy_version,
        "generatedAt": created_at,
        "status": _PREVIEW_STATUS.get(row.get("status"), "preview"),
        "views": views,
        "rationale": f"Library {kind} preview",
        "dataAvailability": {"status": da_status, "sources": sources_summary},
        "warnings": list(row.get("warnings") or []),
        "personalizationApplied": personalization,
        "sourceKind": PREVIEW_SOURCE_KIND,
        "workspaceId": str(row.get("workspace_id") or ""),
        "expiresAt": row.get("expires_at"),
    }
    if validate:
        errs = validate_library_preview_proposal(
            proposal, now=created_at, registry_version=reg_ver, require_views=bool(workspace or proposal_views)
        )
        if errs:
            raise validation(
                "library_schema_or_registry_incompatible",
                f"Invalid Library preview workspace proposal: {'; '.join(errs[:5])}",
                errors=errs[:20],
            )
    base_version = int(row.get("base_dashboard_version") or (workspace or {}).get("dashboardVersion") or 0)
    return {
        "tenant_id": row["tenant_id"],
        "user_id": row["user_id"],
        "proposal": proposal,
        "generation_meta": {
            "workspaceId": row.get("workspace_id"),
            "sourceKind": PREVIEW_SOURCE_KIND,
            "acceptanceMode": "replace" if row.get("workspace_id") else "create",
            "baseWorkspaceId": row.get("workspace_id"),
            "baseWorkspaceEtag": row.get("base_workspace_etag"),
            "baseDashboardVersion": base_version,
            "libraryReleaseId": row.get("release_id"),
            "recipientBindings": {"slots": copy.deepcopy(bindings), "resolvedSources": resolved_sources},
            "registryVersion": reg_ver,
            "library_preview": copy.deepcopy(row),
        },
    }


class LibraryPreviewView:
    """Dict-like view of Library install previews stored as canonical Workspace proposals.

    ``libprev_*`` objects are canonical ``TradingRoomWorkspaceProposal`` envelopes
    (``sourceKind=library_install``) in ``_workspace_proposals`` (SD_FREEZE_LIBRARY_PERSISTENCE §2.1:
    no second preview authority). Every write builds and validates the canonical versioned proposal
    envelope; ``proposal.status`` mirrors ``generation_meta.library_preview.status``.
    """

    _STATUS = _PREVIEW_STATUS

    def __init__(self, store: Any) -> None:
        self._store = store

    def _recs(self) -> Dict[str, Dict[str, Any]]:
        return self._store._workspace_proposals

    def __getitem__(self, key: str) -> Dict[str, Any]:
        rec = self._recs().get(key)
        if rec is None or not is_library_preview_record(rec):
            raise KeyError(key)
        return rec["generation_meta"]["library_preview"]

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key: object) -> bool:
        rec = self._recs().get(key)  # type: ignore[arg-type]
        return rec is not None and is_library_preview_record(rec)

    def put(
        self,
        key: str,
        row: Dict[str, Any],
        *,
        workspace: Optional[Dict[str, Any]] = None,
        proposal_views: Optional[List[Dict[str, Any]]] = None,
        registry_version: Optional[str] = None,
    ) -> Dict[str, Any]:
        ws = workspace
        if ws is None and row.get("workspace_id"):
            ws_rec = self._store._workspaces.get(str(row["workspace_id"]))
            if isinstance(ws_rec, dict):
                ws = ws_rec.get("workspace")
        rec = build_library_preview_proposal_record(
            key, row, workspace=ws, proposal_views=proposal_views, registry_version=registry_version
        )
        self._recs()[key] = rec
        return rec["generation_meta"]["library_preview"]

    def __setitem__(self, key: str, row: Dict[str, Any]) -> None:
        self.put(key, row)

    def __delitem__(self, key: str) -> None:
        if key not in self:
            raise KeyError(key)
        del self._recs()[key]

    def pop(self, key: str, default: Any = None) -> Any:
        row = self.get(key)
        if row is None:
            return default
        del self[key]
        return row

    def keys(self) -> List[str]:
        return [k for k, r in self._recs().items() if is_library_preview_record(r)]

    def values(self) -> List[Dict[str, Any]]:
        return [self[k] for k in self.keys()]

    def items(self) -> List[Tuple[str, Dict[str, Any]]]:
        return [(k, self[k]) for k in self.keys()]

    def __iter__(self) -> Iterator[str]:
        return iter(self.keys())

    def __len__(self) -> int:
        return len(self.keys())

    def sync_status(self) -> None:
        """Mirror each preview row's lifecycle onto its canonical proposal status."""
        for key in self.keys():
            rec = self._recs()[key]
            rec["proposal"]["status"] = self._STATUS.get(rec["generation_meta"]["library_preview"].get("status"), "preview")


class LibraryStoreMixin:
    # Backends whose physical layout cannot hold the full business cap set this (bytes);
    # the effective tenant cap is then min(business cap, ceiling) so admission fails closed.
    LIBRARY_PHYSICAL_CEILING_BYTES: Optional[int] = None

    def effective_tenant_cap_bytes(self) -> int:
        ceiling = self.LIBRARY_PHYSICAL_CEILING_BYTES
        cap = B.LIBRARY_TENANT_AGGREGATE_CAP_BYTES
        return cap if ceiling is None else min(cap, ceiling)

    # ------------------------------------------------------------------
    # in-memory test-double state (never hydrated on PostgresTradingRoomStore)
    # ------------------------------------------------------------------

    def _init_library_state(self) -> None:
        self._lib_assets: Dict[str, Dict[str, Any]] = {}
        self._lib_revisions: Dict[str, Dict[str, Any]] = {}
        self._lib_releases: Dict[str, Dict[str, Any]] = {}
        self._lib_grants: Dict[str, Dict[str, Any]] = {}
        self._lib_collections: Dict[str, Dict[str, Any]] = {}
        self._lib_installations: Dict[str, Dict[str, Any]] = {}
        self._lib_search: Dict[str, Dict[str, Any]] = {}
        self._lib_audit: List[Dict[str, Any]] = []
        self._lib_quota: Dict[str, Dict[str, Any]] = {}
        self._idempotency_receipts: Dict[str, Dict[str, Any]] = {}
        self._atomic_lock = threading.RLock()

    @property
    def assets(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_assets

    @property
    def revisions(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_revisions

    @property
    def releases(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_releases

    @property
    def grants(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_grants

    @property
    def collections(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_collections

    @property
    def installations(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_installations

    @property
    def previews(self) -> "LibraryPreviewView":
        """Library install previews live as canonical Workspace proposals (``sourceKind=library_install``)."""
        return LibraryPreviewView(self)

    @property
    def search_rows(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_search

    # ------------------------------------------------------------------
    # narrow Workspace preview port methods (canonical _workspace_proposals)
    # ------------------------------------------------------------------

    def get_library_preview(self, preview_id: str) -> Optional[Dict[str, Any]]:
        row = self.previews.get(preview_id)
        return copy.deepcopy(row) if row is not None else None

    def list_library_previews(self, *, tenant_id: str, user_id: str) -> List[Dict[str, Any]]:
        return [
            copy.deepcopy(p) for p in self.previews.values()
            if p.get("tenant_id") == tenant_id and p.get("user_id") == user_id
        ]

    def put_library_preview(
        self,
        row: Dict[str, Any],
        *,
        now: str,
        workspace: Optional[Dict[str, Any]] = None,
        proposal_views: Optional[List[Dict[str, Any]]] = None,
        registry_version: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Store a canonical Library preview proposal with 1h TTL and 50-preview/user eviction."""
        now = _norm(now)
        rec = copy.deepcopy(row)
        rec["expires_at"] = _iso(_parse(now) + timedelta(seconds=B.LIBRARY_PREVIEW_TTL_SECONDS))
        mine = sorted(
            (p for p in self.previews.values()
             if p["tenant_id"] == rec["tenant_id"] and p["user_id"] == rec["user_id"]),
            key=lambda p: str(p.get("created_at") or ""),
        )
        overflow = len(mine) - (B.LIBRARY_MAX_PENDING_PREVIEWS_PER_USER - 1)
        for old in mine[: max(overflow, 0)]:
            self.previews.pop(old["preview_id"], None)
        stored = self.previews.put(
            rec["preview_id"], rec, workspace=workspace, proposal_views=proposal_views,
            registry_version=registry_version,
        )
        self.previews.sync_status()
        return copy.deepcopy(stored)

    def update_library_preview_status(self, preview_id: str, status: str) -> None:
        row = self.previews.get(preview_id)
        if row is not None:
            row["status"] = status
            self.previews.sync_status()

    def prune_library_previews(self, now: str, *, tenant_id: Optional[str] = None) -> Tuple[int, List[str]]:
        now_dt = _parse(_norm(now))
        removed = 0
        for pid, prev in list(self.previews.items()):
            if tenant_id and prev.get("tenant_id") != tenant_id:
                continue
            exp = prev.get("expires_at")
            if not exp or _parse(exp) <= now_dt:
                del self.previews[pid]
                removed += 1
        self.previews.sync_status()
        remaining_ins = [
            str(p["installation_id"]) for p in self.previews.values() if p.get("installation_id")
        ]
        return removed, remaining_ins

    # ------------------------------------------------------------------
    # atomic section
    # ------------------------------------------------------------------

    def _snapshot_attrs(self) -> Tuple[str, ...]:
        skip = {"_atomic_lock", "_db_transaction_scoped"}
        return tuple(
            k for k, v in self.__dict__.items()
            if k.startswith("_") and k not in skip and isinstance(v, (dict, list))
        )

    @contextmanager
    def _atomic(self) -> Iterator[None]:
        """Serialize writers and restore a pre-image if the section raises.

        A request-scoped working copy created by the Postgres adapter is
        rolled back by its DB transaction, so the snapshot is skipped there.
        """
        with self._atomic_lock:
            if self.__dict__.get("_db_transaction_scoped", False):
                yield
                return
            snapshot = {a: copy.deepcopy(getattr(self, a)) for a in self._snapshot_attrs()}
            try:
                yield
            except BaseException:
                for attr, value in snapshot.items():
                    setattr(self, attr, value)
                raise

    # ------------------------------------------------------------------
    # idempotency receipts (doc 07 §4 gap 3)
    # ------------------------------------------------------------------

    @staticmethod
    def _receipt_key(tenant_id: str, user_id: str, ctx: IdempotencyContext) -> str:
        return "|".join((tenant_id, user_id, ctx.operation_id, ctx.resource_scope_id, ctx.idempotency_key))

    def _purge_expired_receipts(self, now: str) -> None:
        stale = [
            key for key, row in self._idempotency_receipts.items()
            if row.get("state") == "completed" and str(row.get("expires_at") or "") <= now
        ]
        for key in stale:
            del self._idempotency_receipts[key]

    def idempotency_replay(
        self, tenant_id: str, user_id: str, ctx: Optional[IdempotencyContext], now: str
    ) -> Optional[AtomicCommitResult]:
        if ctx is None:
            return None
        now = _norm(now)
        key = self._receipt_key(tenant_id, user_id, ctx)
        row = self._idempotency_receipts.get(key)
        if row is None:
            return None
        if row.get("state") == "completed" and str(row.get("expires_at") or "") <= now:
            del self._idempotency_receipts[key]
            return None
        if row["request_sha256"] != ctx.request_sha256:
            raise IdempotencyPayloadMismatchError(
                operation_id=ctx.operation_id, idempotency_key=ctx.idempotency_key
            )
        return AtomicCommitResult(
            replayed=True,
            status_code=int(row["response_status"]),
            etag=row.get("response_etag"),
            response_body=copy.deepcopy(row["response_body"]),
            created_at=row.get("created_at"),
        )

    def receipt_storage_plan(
        self, tenant_id: str, user_id: str, body: Dict[str, Any], *, now: str
    ) -> Tuple[int, bool]:
        """Parity with ``library_pg.receipt_storage_plan``: exact added bytes and whether a new >4 KiB payload is written."""
        now_iso = _norm(now)
        raw = canonical_json(body).encode("utf-8")
        if len(raw) > B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES:
            raise LibraryError(
                413, "REQUEST_TOO_LARGE", "idempotency_response_too_large",
                f"Response exceeds the {B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES}-byte immutable replay payload cap",
            )
        if len(raw) <= INLINE_RECEIPT_BODY_BYTES:
            return min(4096, len(raw) + 256), False
        body_sha = hashlib.sha256(raw).hexdigest()
        desc = replay_descriptor(body_sha, len(raw))
        receipt_bytes = min(4096, len(canonical_json(desc).encode("utf-8")) + 256)
        prefix = f"{tenant_id}|{user_id}|"
        exists = any(
            k.startswith(prefix)
            and r.get("payload_sha256") == body_sha
            and str(r.get("expires_at") or "") > now_iso
            for k, r in self._idempotency_receipts.items()
        )
        if exists:
            return receipt_bytes, False
        return receipt_bytes + len(raw), True

    def _record_receipt(
        self,
        tenant_id: str,
        user_id: str,
        ctx: Optional[IdempotencyContext],
        *,
        status: int,
        etag: Optional[str],
        body: Dict[str, Any],
        ref: Dict[str, Any],
        now: str,
    ) -> None:
        if ctx is None:
            return
        self._purge_expired_receipts(now)
        retained = sum(1 for key in self._idempotency_receipts if key.startswith(f"{tenant_id}|{user_id}|"))
        if retained >= B.IDEMPOTENCY_MAX_RETAINED_PER_USER:
            raise quota_error("library_quota_reached", "Idempotency receipt quota reached")
        raw = canonical_json(body).encode("utf-8")
        if len(raw) > B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES:
            raise LibraryError(
                413, "REQUEST_TOO_LARGE", "idempotency_response_too_large",
                f"Response exceeds the {B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES}-byte immutable replay payload cap",
            )
        inline = len(raw) <= INLINE_RECEIPT_BODY_BYTES
        body_sha = hashlib.sha256(raw).hexdigest()
        receipt_bytes = (
            min(4096, len(raw) + 256)
            if inline
            else min(4096, len(canonical_json(replay_descriptor(body_sha, len(raw))).encode("utf-8")) + 256)
        )
        self._idempotency_receipts[self._receipt_key(tenant_id, user_id, ctx)] = {
            "request_sha256": ctx.request_sha256,
            "state": "completed",
            "response_status": status,
            "response_etag": etag,
            "response_mode": "inline" if inline else "immutable_refs",
            "response_body": copy.deepcopy(body),
            "receipt_bytes": receipt_bytes,
            "payload_sha256": None if inline else body_sha,
            "payload_bytes": 0 if inline else len(raw),
            "created_at": now,
            "expires_at": _iso(_parse(now) + timedelta(seconds=B.IDEMPOTENCY_TTL_SECONDS)),
        }

    def record_idempotency_receipt(
        self, tenant_id: str, user_id: str, ctx: Optional[IdempotencyContext], *, status: int,
        etag: Optional[str], body: Dict[str, Any], ref: Dict[str, Any], now: str,
    ) -> None:
        """Record a completed receipt for a mutation that is not a Workspace CAS commit."""
        with self._atomic():
            self._record_receipt(tenant_id, user_id, ctx, status=status, etag=etag, body=body, ref=ref, now=_norm(now))

    # ------------------------------------------------------------------
    # unit of work (request scoped)
    # ------------------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """One atomic section spanning several store/repo calls (memory double: RLock + rollback snapshot)."""
        with self._atomic():
            yield

    def lock_idempotency(
        self, tenant_id: str, user_id: str, operation_id: str, resource_scope_id: str, idempotency_key: str
    ) -> None:
        """Serialize same-key writers. Memory: the transaction RLock already serializes."""
        return None

    def idempotency_receipt_count(self, tenant_id: str, user_id: str) -> int:
        return sum(1 for key in self._idempotency_receipts if key.startswith(f"{tenant_id}|{user_id}|"))

    # ------------------------------------------------------------------
    # quota / budgets (in-memory double; PostgresLibraryRepository runs SQL)
    # ------------------------------------------------------------------

    def _quota_row(self, scope_key: str, tenant_id: str, user_id: Optional[str], day: str) -> Dict[str, Any]:
        row = self._lib_quota.get(scope_key)
        if row is None:
            row = {
                "tenant_id": tenant_id,
                "user_id": user_id,
                "utc_day": day,
                "daily_mutations_count": 0,
                "daily_payload_writes_count": 0,
            }
            self._lib_quota[scope_key] = row
        if row["utc_day"] != day:
            row["utc_day"] = day
            row["daily_mutations_count"] = 0
            row["daily_payload_writes_count"] = 0
        return row

    @staticmethod
    def _receipt_bytes(r: Dict[str, Any]) -> int:
        return json_bytes(r)

    def _receipts_retained_bytes(self, *, tenant_id: str, user_id: Optional[str] = None) -> int:
        prefix = f"{tenant_id}|{user_id}|" if user_id is not None else f"{tenant_id}|"
        total = 0
        seen_payloads: Set[Tuple[str, str, str]] = set()
        for key, row in self._idempotency_receipts.items():
            if not key.startswith(prefix):
                continue
            if "receipt_bytes" not in row:
                total += self._receipt_bytes(row)
                continue
            total += int(row["receipt_bytes"])
            sha = row.get("payload_sha256")
            pbytes = int(row.get("payload_bytes") or 0)
            if sha and pbytes > 0:
                parts = key.split("|", 2)
                pkey = (parts[0], parts[1], str(sha))
                if pkey not in seen_payloads:
                    seen_payloads.add(pkey)
                    total += pbytes
        return total

    def user_retained_payload_bytes(self, tenant_id: str, user_id: str) -> int:
        """Revision payloads plus the user's idempotency receipts/replay payloads (32 MiB/user cap)."""
        total = sum(
            int(r["payload_bytes"])
            for r in self._lib_revisions.values()
            if r["tenant_id"] == tenant_id and r["owner_user_id"] == user_id
        )
        return total + self._receipts_retained_bytes(tenant_id=tenant_id, user_id=user_id)

    def tenant_retained_bytes(self, tenant_id: str) -> int:
        total = sum(int(r["payload_bytes"]) for r in self._lib_revisions.values() if r["tenant_id"] == tenant_id)
        total += sum(int(r.get("listing_bytes") or 0) for r in self._lib_releases.values() if r["tenant_id"] == tenant_id)
        total += sum(int(a.get("metadata_bytes") or 0) for a in self._lib_assets.values() if a["tenant_id"] == tenant_id)
        total += sum(
            int(c.get("record_bytes") or 0) for c in self._lib_collections.values() if c["tenant_id"] == tenant_id
        )
        total += sum(
            int(i.get("record_bytes") or 0) for i in self._lib_installations.values() if i["tenant_id"] == tenant_id
        )
        total += sum(json_bytes(r["projection_json"]) for r in self._lib_search.values() if r["tenant_id"] == tenant_id)
        total += sum(json_bytes(r) for r in self.previews.values() if r.get("tenant_id") == tenant_id)
        total += sum(json_bytes(r) for r in self._lib_grants.values() if r.get("tenant_id") == tenant_id)
        total += sum(json_bytes(r) for r in self._lib_audit if r.get("tenant_id") == tenant_id)
        total += self._receipts_retained_bytes(tenant_id=tenant_id)
        return total

    def tenant_release_count(self, tenant_id: str) -> int:
        return sum(1 for r in self._lib_releases.values() if r["tenant_id"] == tenant_id)

    def admit_payload_bytes(
        self, tenant_id: str, user_id: str, add_bytes: int, *, now: str, replacing_bytes: int = 0
    ) -> None:
        """Raise 429 unless ``add_bytes`` fits the 32 MiB/user and 64 GiB tenant caps."""
        if add_bytes <= 0:
            return
        user_over = (
            self.user_retained_payload_bytes(tenant_id, user_id) - replacing_bytes + add_bytes
            > B.LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER
        )
        if user_over:
            self._prune(now, tenant_id=tenant_id, user_id=user_id)
            if (
                self.user_retained_payload_bytes(tenant_id, user_id) - replacing_bytes + add_bytes
                > B.LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER
            ):
                raise quota_error("library_quota_reached", "Library payload quota (32 MiB per user) reached")
        if self.tenant_retained_bytes(tenant_id) + add_bytes > self.effective_tenant_cap_bytes():
            self._prune(now, tenant_id=tenant_id)
            if self.tenant_retained_bytes(tenant_id) + add_bytes > self.effective_tenant_cap_bytes():
                raise quota_error("library_quota_reached", "Library tenant aggregate storage cap reached")

    def lock_receipt_quota(self, tenant_id: str, user_id: str, *, now: str) -> None:
        """Lock quota rows before Workspace state lock (memory: transaction RLock already serializes)."""
        return None

    def admit_receipt_quota(
        self, tenant_id: str, user_id: str, body: Dict[str, Any], *, now: str
    ) -> None:
        """Apply shared SD §1.6 receipt mutation, payload-write, and byte budgets before persisting a receipt."""
        now_iso = _norm(now)
        add_bytes, writes_new_payload = self.receipt_storage_plan(tenant_id, user_id, body, now=now_iso)
        self._admit_mutation(tenant_id, user_id, now=now_iso, payload_write=writes_new_payload, metadata_bytes=0)
        self.admit_payload_bytes(tenant_id, user_id, add_bytes, now=now_iso)

    def _admit_payload_write(self, tenant_id: str, user_id: str, *, now: str) -> None:
        day = now[:10]
        user_row = self._quota_row(f"user:{tenant_id}:{user_id}", tenant_id, user_id, day)
        if user_row["daily_payload_writes_count"] >= B.LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER:
            raise quota_error("library_daily_quota_exceeded", "Daily Library payload-write quota reached")
        user_row["daily_payload_writes_count"] += 1

    def _admit_mutation(
        self,
        tenant_id: str,
        user_id: str,
        *,
        now: str,
        payload_write: bool,
        metadata_bytes: int,
    ) -> None:
        if metadata_bytes > B.LIBRARY_MAX_METADATA_BYTES_PER_OP:
            raise LibraryError(
                413, "REQUEST_TOO_LARGE", "library_metadata_too_large",
                f"Library metadata exceeds {B.LIBRARY_MAX_METADATA_BYTES_PER_OP} bytes per operation",
            )
        day = now[:10]
        marker_key = f"cleanup:daily:{tenant_id}"
        marker = self._lib_quota.get(marker_key)
        if marker is None or marker.get("utc_day") != day:
            self._prune(now, tenant_id=tenant_id)
            self._lib_quota[marker_key] = {"utc_day": day, "tenant_id": tenant_id, "user_id": None}
        self._quota_row(f"tenant:{tenant_id}", tenant_id, None, day)
        user_row = self._quota_row(f"user:{tenant_id}:{user_id}", tenant_id, user_id, day)
        if user_row["daily_mutations_count"] >= B.LIBRARY_DAILY_MUTATIONS_PER_USER:
            raise quota_error("library_daily_quota_exceeded", "Daily Library mutation quota reached")
        if payload_write and user_row["daily_payload_writes_count"] >= B.LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER:
            raise quota_error("library_daily_quota_exceeded", "Daily Library payload-write quota reached")
        user_row["daily_mutations_count"] += 1
        if payload_write:
            user_row["daily_payload_writes_count"] += 1

    def library_quota_snapshot(self, tenant_id: str, user_id: str, now: str) -> Dict[str, Any]:
        day = now[:10]
        row = self._lib_quota.get(f"user:{tenant_id}:{user_id}") or {}
        same_day = row.get("utc_day") == day
        return {
            "dailyMutations": int(row.get("daily_mutations_count", 0)) if same_day else 0,
            "dailyMutationLimit": B.LIBRARY_DAILY_MUTATIONS_PER_USER,
            "dailyPayloadWrites": int(row.get("daily_payload_writes_count", 0)) if same_day else 0,
            "dailyPayloadWriteLimit": B.LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER,
            "retainedPayloadBytes": self.user_retained_payload_bytes(tenant_id, user_id),
            "retainedPayloadLimitBytes": B.LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER,
            "tenantRetainedBytes": self.tenant_retained_bytes(tenant_id),
            "tenantCapBytes": self.effective_tenant_cap_bytes(),
            "tenantReleaseCount": self.tenant_release_count(tenant_id),
            "tenantReleaseLimit": B.LIBRARY_MAX_TENANT_RELEASES,
        }

    # ------------------------------------------------------------------
    # cleanup (daily + quota-triggered; no new scheduler)
    # ------------------------------------------------------------------

    def _referenced_revision_ids(self) -> Set[str]:
        ref = {r["revision_id"] for r in self._lib_releases.values()}
        ref |= {i["installed_revision_id"] for i in self._lib_installations.values()}
        ref |= {a["current_draft_revision_id"] for a in self._lib_assets.values() if a.get("current_draft_revision_id")}
        return ref

    def _prune(self, now: str, *, tenant_id: Optional[str] = None, user_id: Optional[str] = None) -> Dict[str, int]:
        removed = {"revisions": 0, "releases": 0, "audit": 0, "receipts": 0, "previews": 0, "grants": 0, "installations": 0}
        now_dt = _parse(now)
        referenced = self._referenced_revision_ids()
        for rev_id, rev in list(self._lib_revisions.items()):
            if tenant_id and rev["tenant_id"] != tenant_id:
                continue
            if user_id and rev["owner_user_id"] != user_id:
                continue
            if rev_id in referenced:
                continue
            after = rev.get("prunable_after")
            if after and _parse(after) <= now_dt:
                del self._lib_revisions[rev_id]
                removed["revisions"] += 1
        installed_release_ids = {
            i["release_id"] for i in self._lib_installations.values() if i["status"] in ("active", "revoked_blocked")
        }
        for rel_id, rel in list(self._lib_releases.items()):
            if tenant_id and rel["tenant_id"] != tenant_id:
                continue
            if rel["publication_state"] == "revoked":
                continue  # permanent safety tombstone
            after = rel.get("retired_prunable_after")
            if after and _parse(after) <= now_dt and rel_id not in installed_release_ids:
                if any(i["release_id"] == rel_id for i in self._lib_installations.values()):
                    continue
                del self._lib_releases[rel_id]
                removed["releases"] += 1
        removed_previews, pending_targets_list = self.prune_library_previews(now, tenant_id=tenant_id)
        removed["previews"] = removed_previews
        grant_cut = now_dt - timedelta(seconds=B.REVOKED_GRANT_PRUNE_SECONDS)
        for gid, grant in list(self._lib_grants.items()):
            if tenant_id and grant.get("tenant_id") != tenant_id:
                continue
            if grant.get("revoked_at") and _parse(grant["revoked_at"]) <= grant_cut:
                del self._lib_grants[gid]
                removed["grants"] += 1
        ins_cut = now_dt - timedelta(seconds=B.INSTALLATION_RETIRED_PRUNE_SECONDS)
        rollback_targets = {
            i.get("previous_installation_id") for i in self._lib_installations.values()
            if i["status"] in ("active", "revoked_blocked") and i.get("previous_installation_id")
        }
        pending_targets = set(pending_targets_list)
        for iid, ins in list(self._lib_installations.items()):
            if tenant_id and ins["tenant_id"] != tenant_id:
                continue
            if ins["status"] not in ("uninstalled", "upgraded", "rolled_back", "retired"):
                continue
            if iid in rollback_targets or iid in pending_targets:
                continue
            if _parse(ins.get("uninstalled_at") or ins.get("updated_at") or now) <= ins_cut:
                del self._lib_installations[iid]
                removed["installations"] += 1
        before = len(self._lib_audit)
        self._lib_audit = [a for a in self._lib_audit if str(a.get("expires_at") or "") > now]
        removed["audit"] = before - len(self._lib_audit)
        before_r = len(self._idempotency_receipts)
        self._purge_expired_receipts(now)
        removed["receipts"] = before_r - len(self._idempotency_receipts)
        return removed

    def library_cleanup(self, *, now: str, tenant_id: Optional[str] = None, workspace_scope: bool = True) -> Dict[str, int]:
        with self._atomic():
            return self._prune(_norm(now), tenant_id=tenant_id)

    def _append_audit_row(self, row: Dict[str, Any]) -> None:
        self._lib_audit.append(copy.deepcopy(row))

    def list_library_audit(self, tenant_id: str, *, asset_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return [
            copy.deepcopy(a)
            for a in self._lib_audit
            if a["tenant_id"] == tenant_id and (asset_id is None or a.get("asset_id") == asset_id)
        ]

    # ------------------------------------------------------------------
    # workspace atomic CAS (doc 07 §4 gaps 1, 2, 4)
    # ------------------------------------------------------------------

    def _cas_workspace(
        self,
        *,
        workspace: Dict[str, Any],
        tenant_id: str,
        user_id: str,
        expected_etag: Optional[str],
        create_if_absent: bool,
        etag_of: Callable[[Dict[str, Any]], str],
    ) -> None:
        """Verify If-Match against the *stored* workspace; raises on mismatch."""
        workspace_id = str(workspace["id"])
        existing = self._workspaces.get(workspace_id)
        if create_if_absent:
            if expected_etag != WORKSPACE_NONE_ETAG:
                raise WorkspaceCasConflictError(
                    "workspace_etag_mismatch", current_etag=WORKSPACE_NONE_ETAG, current_version=0
                )
            strategy_id = str(workspace.get("strategyId") or "")
            clash = existing
            if clash is None:
                for rec in self._workspaces.values():
                    ws = rec.get("workspace") or {}
                    if (
                        rec.get("tenant_id") == tenant_id
                        and rec.get("user_id") == user_id
                        and str(ws.get("strategyId") or "") == strategy_id
                    ):
                        clash = rec
                        break
            if clash is not None:
                cws = clash.get("workspace") or {}
                raise WorkspaceCasConflictError(
                    "workspace_already_exists",
                    current_etag=etag_of(cws),
                    current_version=int(cws.get("dashboardVersion") or 0),
                    current_workspace_id=str(cws.get("id") or ""),
                )
            return
        if existing is None or existing.get("tenant_id") != tenant_id or existing.get("user_id") != user_id:
            raise WorkspaceCasConflictError(
                "workspace_not_found", current_etag=None, current_version=None, current_workspace_id=workspace_id
            )
        current = existing["workspace"]
        current_etag = etag_of(current)
        if not expected_etag or expected_etag != current_etag:
            raise WorkspaceCasConflictError(
                "workspace_etag_mismatch",
                current_etag=current_etag,
                current_version=int(current.get("dashboardVersion") or 0),
                current_workspace_id=workspace_id,
            )

    def _apply_workspace_commit(
        self,
        *,
        workspace: Dict[str, Any],
        tenant_id: str,
        user_id: str,
        version_kwargs: Dict[str, Any],
        proposal_update: Optional[Dict[str, Any]],
        decision_entry: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        self.upsert_workspace(workspace, tenant_id=tenant_id, user_id=user_id)
        version = self.record_workspace_version(
            workspace, tenant_id=tenant_id, user_id=user_id, **version_kwargs
        )
        if proposal_update:
            kind = proposal_update["kind"]
            if kind == "workspace_proposal":
                self.upsert_workspace_proposal(
                    proposal_update["proposal"],
                    tenant_id=tenant_id,
                    user_id=user_id,
                    generation_meta=proposal_update.get("meta"),
                )
            else:
                self.upsert_widget_revision_proposal(
                    proposal_update["proposal"],
                    tenant_id=tenant_id,
                    user_id=user_id,
                    trigger_meta=proposal_update.get("meta"),
                )
        if decision_entry:
            entry = {**decision_entry, "versionId": version["id"]}
            self.record_workspace_revision_decision(
                str(workspace["id"]), entry, tenant_id=tenant_id, user_id=user_id
            )
        return version

    def _assert_proposal_pending(self, proposal_update: Optional[Dict[str, Any]], workspace: Dict[str, Any]) -> None:
        """Re-verify, inside the commit lock, that the proposal being accepted is still ``preview``."""
        if not proposal_update:
            return
        new = proposal_update["proposal"]
        if new.get("status") == "preview":
            return  # not an accept/reject transition
        is_workspace = proposal_update["kind"] == "workspace_proposal"
        pid = str((new.get("proposalId") or new.get("id")) if is_workspace else (new.get("id") or new.get("proposalId")) or "")
        if not pid:
            raise WorkspaceCasConflictError(
                "proposal_not_pending", current_etag=None, current_version=None,
                current_workspace_id=str(workspace.get("id") or "") or None)
        rec = self.get_workspace_proposal_record(pid) if is_workspace else self.get_widget_revision_proposal_record(pid)
        if rec is None or (rec.get("proposal") or {}).get("status") != "preview":
            raise WorkspaceCasConflictError(
                "proposal_not_pending", current_etag=None, current_version=None,
                current_workspace_id=str(workspace.get("id") or "") or None)

    def commit_workspace_mutation(
        self,
        *,
        tenant_id: str,
        user_id: str,
        workspace: Dict[str, Any],
        expected_etag: Optional[str],
        create_if_absent: bool,
        etag_of: Callable[[Dict[str, Any]], str],
        version_kwargs: Dict[str, Any],
        proposal_update: Optional[Dict[str, Any]] = None,
        decision_entry: Optional[Dict[str, Any]] = None,
        idempotency: Optional[IdempotencyContext] = None,
        receipt_extra: Optional[Dict[str, Any]] = None,
        status_code: int = 200,
        now: str,
    ) -> AtomicCommitResult:
        """CAS + workspace + version + proposal + decision + receipt in ONE commit."""
        now = _norm(now)
        with self._atomic():
            replay = self.idempotency_replay(tenant_id, user_id, idempotency, now)
            if replay is not None:
                return replay
            self._cas_workspace(
                workspace=workspace,
                tenant_id=tenant_id,
                user_id=user_id,
                expected_etag=expected_etag,
                create_if_absent=create_if_absent,
                etag_of=etag_of,
            )
            self._assert_proposal_pending(proposal_update, workspace)
            version = self._apply_workspace_commit(
                workspace=workspace,
                tenant_id=tenant_id,
                user_id=user_id,
                version_kwargs=version_kwargs,
                proposal_update=proposal_update,
                decision_entry=decision_entry,
            )
            etag = etag_of(workspace)
            body = {
                "workspaceId": workspace["id"],
                "versionId": version["id"],
                "dashboardVersion": workspace.get("dashboardVersion"),
                "etag": etag,
                "workspaceSnapshot": copy.deepcopy(workspace),
                "versionSnapshot": compact_version_snapshot(version, workspace),
                **(receipt_extra or {}),
            }
            if idempotency is not None:
                self.admit_receipt_quota(tenant_id, user_id, body, now=now)
                self._record_receipt(
                    tenant_id, user_id, idempotency,
                    status=status_code, etag=etag, body=body,
                    ref={"workspaceId": workspace["id"], "versionId": version["id"]}, now=now,
                )
            return AtomicCommitResult(
                replayed=False,
                status_code=status_code,
                etag=etag,
                response_body=body,
                workspace=copy.deepcopy(workspace),
                version=copy.deepcopy(version),
                created_at=now,
            )

    def commit_library_workspace_operation(
        self,
        *,
        tenant_id: str,
        user_id: str,
        operation_id: str,
        operation_type: str,
        now: str,
        correlation_id: str,
        idempotency: Optional[IdempotencyContext],
        workspace_id: str,
        expected_etag: Optional[str],
        etag_of: Callable[[Dict[str, Any]], str],
        build_fn: Callable[["LibraryStoreMixin", Dict[str, Any]], Dict[str, Any]],
    ) -> AtomicCommitResult:
        """Workspace-side CAS/version/decision/preview commit participating in the caller's UoW.

        Library tables, quota, audit, and idempotency receipts are owned by :class:`LibraryRepository`
        inside the same ambient unit of work (no whole-tenant ``_lib_*`` state is loaded or saved here).
        """
        now = _norm(now)
        with self._atomic():
            if idempotency is not None:
                replay = self.idempotency_replay(tenant_id, user_id, idempotency, now)
                if replay is not None:
                    return replay
            record = self._workspaces.get(workspace_id)
            if record is None or record.get("tenant_id") != tenant_id or record.get("user_id") != user_id:
                raise WorkspaceCasConflictError(
                    "workspace_not_found", current_etag=None, current_version=None,
                    current_workspace_id=workspace_id,
                )
            current = copy.deepcopy(record["workspace"])
            current_etag = etag_of(current)
            if not expected_etag or expected_etag != current_etag:
                raise WorkspaceCasConflictError(
                    "workspace_etag_mismatch",
                    current_etag=current_etag,
                    current_version=int(current.get("dashboardVersion") or 0),
                    current_workspace_id=workspace_id,
                )
            built = build_fn(self, current)
            workspace = built["workspace"]
            version = self._apply_workspace_commit(
                workspace=workspace,
                tenant_id=tenant_id,
                user_id=user_id,
                version_kwargs=built["version_kwargs"],
                proposal_update=None,
                decision_entry=built.get("decision_entry"),
            )
            etag = etag_of(workspace)
            body = {
                "workspaceId": workspace["id"],
                "versionId": version["id"],
                "dashboardVersion": workspace.get("dashboardVersion"),
                "etag": etag,
                **(built.get("body") or {}),
                "workspace": copy.deepcopy(workspace),
                "version": copy.deepcopy(version),
                "installation": copy.deepcopy(built.get("installation")),
            }
            self.previews.sync_status()
            if idempotency is not None:
                self.admit_receipt_quota(tenant_id, user_id, body, now=now)
                self._record_receipt(
                    tenant_id, user_id, idempotency,
                    status=200, etag=etag, body=body, ref=built.get("ref") or {"workspaceId": workspace["id"]},
                    now=now,
                )
            return AtomicCommitResult(
                replayed=False, status_code=200, etag=etag, response_body=body,
                workspace=copy.deepcopy(workspace), version=copy.deepcopy(version),
                installation=copy.deepcopy(built.get("installation")),
                created_at=now,
            )
