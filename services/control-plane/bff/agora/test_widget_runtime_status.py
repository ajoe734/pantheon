"""Comprehensive tests for WP-7 D1 BE: canonical plugin records + authorized status endpoint.

Covers:
  * Canonical PluginArtifactManifestV1 validation & digesting (§2.1 / §4).
  * Canonical proposal -> independent review -> release -> deprecation -> terminal revocation
    persistence, CAS, immutability, daily ordinary quota (100/day) vs reserved emergency
    revocation envelope, and TTL cleanup (both Memory and real PostgreSQL 16 when
    ``TEST_DATABASE_URL`` is set).
  * Context-authorized POST & GET /bff/agora/widget-runtime/status: auth/tenant isolation,
    404 private masking, 409 revision conflict, 413 oversize, 422 schema/param validation,
    429 rate limiting with Retry-After, 503 missing/failing authority & deadline fail-closed,
    120s lease, full vs unchanged (HTTP 200, never 304), Registry pin & host API checks,
    plugin revocation, and server-derived Library tombstone enforcement.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from services.control_plane.bff.agora import widget_registry as wr
from services.control_plane.bff.agora.router import create_agora_router
from services.control_plane.bff.agora.trading_room import library_pg
from services.control_plane.bff.agora.trading_room.library_repository import (
    MemoryLibraryRepository,
    PostgresLibraryRepository,
)
from services.control_plane.bff.agora.trading_room.library_store import (
    build_library_preview_proposal_record,
)
from services.control_plane.bff.agora.trading_room.routes.common import (
    _proposal_etag,
    _revision_proposal_etag,
    _workspace_etag,
)
from services.control_plane.bff.agora.trading_room.store import (
    PostgresTradingRoomStore,
    TradingRoomStore,
)
from services.control_plane.bff.agora.trading_room.transaction import postgres_transaction
from services.control_plane.bff.agora.widget_runtime_records import (
    CURRENT_PLUGIN_HOST_API_VERSION,
    PLUGIN_MAX_ORDINARY_MUTATIONS_PER_DAY,
    MemoryPluginRuntimeRecordStore,
    PluginRecordConflictError,
    PluginRecordQuotaError,
    PluginRecordValidationError,
    PostgresPluginRuntimeRecordStore,
    canonicalize_artifact_manifest,
    compute_artifact_digest,
    validate_artifact_manifest,
)
from services.control_plane.bff.agora.widget_runtime_status import (
    PLUGIN_STATUS_LEASE_SECONDS,
    PluginStatusRateLimiter,
    WidgetRuntimeStatusService,
    _response_validator,
    create_widget_runtime_status_router,
)
from services.control_plane.bff.auth.policy import (
    bff_error,
    extract_identity,
    require_operator_role,
    require_read_role,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
MIGRATION_002_PATH = (
    REPO_ROOT
    / "services"
    / "control-plane"
    / "bff"
    / "agora"
    / "trading_room"
    / "migrations"
    / "002_agora_plugin_runtime_records.sql"
)
STORAGE_MANIFEST_PATH = REPO_ROOT / "docs" / "operations" / "storage-manifest.json"

TEST_PG_DSN = os.getenv("TEST_DATABASE_URL", "")
requires_pg = pytest.mark.skipif(not TEST_PG_DSN, reason="TEST_DATABASE_URL is not set")


# ── Shared fixtures & helpers ───────────────────────────────────────────────

class _Clock:
    def __init__(self, initial: str = "2026-12-09T06:00:00Z") -> None:
        self.current = datetime.fromisoformat(initial.replace("Z", "+00:00"))

    def now(self) -> str:
        return self.current.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def advance(self, **kwargs: Any) -> str:
        self.current += timedelta(**kwargs)
        return self.now()


def _sha(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


def _raw_sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _sample_manifest(
    *,
    plugin_id: str = "candidate-funnel-bars",
    plugin_version: str = "1.0.0",
    host_api_version: str = CURRENT_PLUGIN_HOST_API_VERSION,
    js_label: str = "entry-v1",
    css_label: str = "style-v1",
) -> Dict[str, Any]:
    return {
        "manifest_version": "1.0",
        "plugin_id": plugin_id,
        "plugin_version": plugin_version,
        "host_api_version": host_api_version,
        "source_digest": _sha(f"src:{plugin_id}:{plugin_version}"),
        "build_recipe_digest": _sha(f"recipe:{plugin_id}:{plugin_version}"),
        "entry": "assets/candidate-funnel.js",
        "files": [
            {"path": "assets/candidate-funnel.css", "kind": "css", "bytes": 1024, "sha256": _raw_sha(css_label)},
            {"path": "assets/candidate-funnel.js", "kind": "js", "bytes": 4096, "sha256": _raw_sha(js_label)},
        ],
    }


_TEST_REG_VERSION = "widget_registry.v4"
_TEST_REG_CHECKSUM = _sha("registry-v4-test-bytes")


def _make_registry_pin_resolver(
    *,
    manifest: Dict[str, Any],
    artifact_digest: str,
    widget_type: str = "candidate_funnel",
    reg_version: str = _TEST_REG_VERSION,
    reg_checksum: str = _TEST_REG_CHECKSUM,
):
    entries = {
        widget_type: {
            "widget_type": widget_type,
            "renderer": "plugin",
            "status": "active",
            "allowed_data_sources": ["agora.candidate.members"],
            "plugin": {
                "plugin_id": manifest["plugin_id"],
                "plugin_version": manifest["plugin_version"],
                "artifact_digest": artifact_digest,
                "host_api_version": manifest["host_api_version"],
                "accepts_chart_spec": False,
                "config_schema": {"type": "object"},
            },
        }
    }

    def _resolve(version: Any, checksum: Any) -> Tuple[Dict[str, Any], str]:
        if version == reg_version and checksum == reg_checksum:
            return entries, reg_checksum
        return wr.resolve_registry_pin(version, checksum)

    return _resolve


def _make_plugin_widget(
    *,
    widget_id: str = "w-funnel-1",
    widget_type: str = "candidate_funnel",
    manifest: Dict[str, Any],
    artifact_digest: str,
    reg_version: str = _TEST_REG_VERSION,
    reg_checksum: str = _TEST_REG_CHECKSUM,
) -> Dict[str, Any]:
    pin = {
        "plugin_id": manifest["plugin_id"],
        "plugin_version": manifest["plugin_version"],
        "artifact_digest": artifact_digest,
        "host_api_version": manifest["host_api_version"],
    }
    return {
        "spec_version": "2.2",
        "widget_id": widget_id,
        "widget_type": widget_type,
        "title": "Candidate Funnel",
        "data_source_id": "agora.candidate.members",
        "registry_version": reg_version,
        "registry_checksum": reg_checksum,
        "render_mode": "plugin",
        "plugin": {**pin, "config": {}},
        "dependency_pins": {
            "registry": {"version": reg_version, "checksum": reg_checksum},
            "plugin": pin,
        },
        "sensitivity": "user_private",
    }


def _seed_approved_release(
    store: Any,
    *,
    manifest: Optional[Dict[str, Any]] = None,
    proposal_id: str = "prop-funnel-1",
    widget_type: str = "candidate_funnel",
    reg_version: str = _TEST_REG_VERSION,
    reg_checksum: str = _TEST_REG_CHECKSUM,
    initial_state: str = "active",
    now: str = "2026-12-09T06:00:00Z",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    mf = manifest or _sample_manifest()
    store.create_proposal(
        proposal_id=proposal_id,
        widget_type=widget_type,
        source_repo="ajoe734/execute-plans",
        source_pr_ref="PR#1202",
        source_commit_sha="ab38c675e422a9f2f695695a45510a21e3252895",
        artifact_manifest=mf,
        required_data_sources=["agora.candidate.members"],
        allowed_interactions=["select_candidate"],
        sensitivity="user_private",
        proposer_id="Antigravity2",
        ci_evidence_refs=["ci://run/1001"],
        now=now,
    )
    store.review_proposal(
        proposal_id,
        decision="approved",
        reviewer_id="Claude2",
        review_decision_ref="review://pantheon/approve/1001",
        review_notes="Independent review passed",
        now=now,
    )
    rel = store.register_release_state(
        proposal_id=proposal_id,
        registry_version=reg_version,
        registry_checksum=reg_checksum,
        actor_id="release-bot",
        initial_state=initial_state,
        now=now,
    )
    return mf, rel


def _build_http_app(
    *,
    trading_room_store: Any,
    plugin_record_store: Any,
    clock: _Clock,
    registry_pin_resolver: Any = None,
    rate_limiter: Optional[PluginStatusRateLimiter] = None,
    execution_deadline_seconds: float = 5.0,
    library_repository: Any = None,
    uow_factory: Any = None,
) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(HTTPException)
    @app.exception_handler(StarletteHTTPException)
    async def _http_exc_handler(request, exc):
        headers = getattr(exc, "headers", None) or {}
        if isinstance(exc.detail, dict) and "error" in exc.detail:
            return JSONResponse(status_code=exc.status_code, content=exc.detail, headers=headers)
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": "HTTP_ERROR", "message": str(exc.detail)}},
            headers=headers,
        )

    app.include_router(
        create_widget_runtime_status_router(
            extract_identity=extract_identity,
            require_read_role=require_read_role,
            bff_error=bff_error,
            utc_now=clock.now,
            trading_room_store=trading_room_store,
            plugin_record_store=plugin_record_store,
            registry_pin_resolver=registry_pin_resolver,
            rate_limiter=rate_limiter,
            execution_deadline_seconds=execution_deadline_seconds,
            library_repository=library_repository,
            uow_factory=uow_factory,
        )
    )
    return app


def _seed_workspace(
    tr_store: TradingRoomStore,
    *,
    workspace_id: str = "ws-1",
    tenant_id: str = "pantheon-dev",
    user_id: str = "trader-alice",
    widgets: Sequence[Dict[str, Any]],
) -> Tuple[Dict[str, Any], str]:
    ws = {
        "id": workspace_id,
        "userId": user_id,
        "strategyId": "strat-1",
        "strategyVersion": "v1",
        "dashboardVersion": 1,
        "views": [{"view_id": "v-main", "widgets": list(widgets), "placements": []}],
        "createdAt": "2026-12-09T06:00:00Z",
        "updatedAt": "2026-12-09T06:00:00Z",
    }
    tr_store.upsert_workspace(ws, tenant_id=tenant_id, user_id=user_id)
    return ws, _workspace_etag(ws)


def _library_repo_and_uow(tr_store: TradingRoomStore):
    if getattr(tr_store, "schema", None) and getattr(tr_store, "_connect", None):
        return (
            PostgresLibraryRepository(tr_store.schema, connect=tr_store._connect),
            lambda _c=tr_store._connect: postgres_transaction(_c),
        )
    return MemoryLibraryRepository(tr_store), tr_store.transaction


def _seed_library_installation(
    tr_store: TradingRoomStore,
    *,
    tenant_id: str = "pantheon-dev",
    user_id: str = "trader-alice",
    workspace_id: str = "ws-1",
    widget: Dict[str, Any],
    asset_id: str = "liba_plugin_1",
    revision_id: str = "librv_plugin_1",
    release_id: str = "librel_plugin_1",
    installation_id: str = "libins_plugin_1",
    publication_state: str = "published",
    visibility: str = "tenant_published",
) -> None:
    now = "2026-12-09T06:00:00Z"
    payload_sha = hashlib.sha256(json.dumps(widget, sort_keys=True).encode("utf-8")).hexdigest()
    repo, uow_factory = _library_repo_and_uow(tr_store)

    with uow_factory():
        repo.put_asset(
            {
                "asset_id": asset_id,
                "tenant_id": tenant_id,
                "owner_user_id": "publisher-bob",
                "asset_kind": "widget",
                "visibility": visibility,
                "status": "active",
                "title": "Candidate Funnel Widget",
                "description": "Reviewed plugin widget",
                "categories": ["funnel"],
                "tags": ["plugin"],
                "current_draft_revision_id": revision_id,
                "latest_release_id": release_id,
                "latest_release_number": 1,
                "sensitivity": "user_private",
                "can_export": False,
                "origin_type": "authored",
                "origin_ref": None,
                "attribution_verified": True,
                "metadata_bytes": 256,
                "etag": '"asset-1"',
                "created_at": now,
                "updated_at": now,
                "deleted_at": None,
            }
        )
        repo.put_revision(
            {
                "revision_id": revision_id,
                "asset_id": asset_id,
                "tenant_id": tenant_id,
                "owner_user_id": "publisher-bob",
                "revision_number": 1,
                "revision_kind": "sanitized_publication",
                "canonical_schema_id": "widget_spec.v2_2",
                "canonical_payload": copy.deepcopy(widget),
                "content_sha256": payload_sha,
                "dependency_lock": copy.deepcopy(widget.get("dependency_pins") or {}),
                "parameter_slots": [],
                "required_sources": ["agora.candidate.members"],
                "sensitivity": "user_private",
                "can_export": False,
                "payload_bytes": len(json.dumps(widget).encode("utf-8")),
                "created_at": now,
                "prunable_after": None,
            }
        )
        repo.put_release(
            {
                "release_id": release_id,
                "asset_id": asset_id,
                "tenant_id": tenant_id,
                "publisher_user_id": "publisher-bob",
                "release_number": 1,
                "release_version": "1.0.0",
                "compatibility_class": "minor",
                "revision_id": revision_id,
                "content_sha256": payload_sha,
                "dependency_lock": copy.deepcopy(widget.get("dependency_pins") or {}),
                "publication_state": publication_state,
                "visibility": visibility,
                "listing_title": "Candidate Funnel Widget",
                "listing_summary": "Reviewed plugin widget",
                "categories": ["funnel"],
                "tags": ["plugin"],
                "thumbnail_ref": None,
                "replacement_release_id": None,
                "deprecation_reason": None,
                "revocation_reason": "security_issue" if publication_state == "revoked" else None,
                "revoked_at": now if publication_state == "revoked" else None,
                "revoked_by": "sec-ops" if publication_state == "revoked" else None,
                "unlisted_at": now if publication_state == "unlisted" else None,
                "listing_bytes": 256,
                "published_at": now,
                "updated_at": now,
                "retired_prunable_after": None,
            }
        )
        repo.put_installation(
            {
                "installation_id": installation_id,
                "tenant_id": tenant_id,
                "recipient_user_id": user_id,
                "workspace_id": workspace_id,
                "workspace_version_id": "trdv_ws-1_v1",
                "asset_id": asset_id,
                "release_id": release_id,
                "installed_revision_id": revision_id,
                "asset_kind": "widget",
                "pinned_release_number": 1,
                "pinned_release_version": "1.0.0",
                "dependency_lock": copy.deepcopy(widget.get("dependency_pins") or {}),
                "recipient_bindings": {},
                "installed_view_ids": ["v-main"],
                "installed_widget_ids": [widget["widget_id"]],
                "status": "active",
                "previous_installation_id": None,
                "source_proposal_id": "libprev_1",
                "record_bytes": 512,
                "installed_at": now,
                "updated_at": now,
                "uninstalled_at": None,
            }
        )


def _set_library_release_state(
    tr_store: TradingRoomStore, *, tenant_id: str, release_id: str, state: str
) -> None:
    repo, uow_factory = _library_repo_and_uow(tr_store)
    with uow_factory():
        rel = repo.get_release(release_id, for_update=True)
        assert rel is not None and rel["tenant_id"] == tenant_id
        rel["publication_state"] = state
        rel["updated_at"] = "2026-12-09T06:01:00Z"
        if state == "revoked":
            rel["revoked_at"] = "2026-12-09T06:01:00Z"
            rel["revoked_by"] = "sec-ops"
            rel["revocation_reason"] = "cve-test"
        elif state == "unlisted":
            rel["unlisted_at"] = "2026-12-09T06:01:00Z"
        repo.put_release(rel)


def _seed_library_preview_proposal(
    tr_store: TradingRoomStore,
    *,
    preview_id: str,
    tenant_id: str = "pantheon-dev",
    user_id: str = "trader-alice",
    workspace_id: str = "ws-1",
    asset_id: str = "liba_plugin_1",
    release_id: str = "librel_plugin_1",
    revision_id: str = "librv_plugin_1",
) -> Tuple[Dict[str, Any], str]:
    preview_row = {
        "preview_id": preview_id,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "workspace_id": workspace_id,
        "asset_id": asset_id,
        "release_id": release_id,
        "revision_id": revision_id,
        "status": "preview",
        "created_at": "2026-12-09T06:00:00Z",
        "expires_at": "2026-12-09T07:00:00Z",
    }
    rec = build_library_preview_proposal_record(
        preview_id,
        preview_row,
        proposal_views=[],
        validate=True,
    )
    tr_store.upsert_workspace_proposal(
        rec["proposal"],
        tenant_id=tenant_id,
        user_id=user_id,
        generation_meta=rec["generation_meta"],
    )
    prop_rec = tr_store.get_workspace_proposal_record(preview_id)
    assert prop_rec is not None
    return prop_rec, _proposal_etag(prop_rec["proposal"])


# ── 1. Canonical PluginArtifactManifestV1 tests ─────────────────────────────

def test_manifest_canonical_digest_and_dependency_sensitivity():
    m1 = _sample_manifest(css_label="css-v1")
    m2 = _sample_manifest(css_label="css-v2")
    raw1 = canonicalize_artifact_manifest(m1)
    assert not raw1.endswith(b"\n")
    assert not raw1.startswith(b"\xef\xbb\xbf")
    d1 = compute_artifact_digest(m1)
    d2 = compute_artifact_digest(m2)
    assert d1.startswith("sha256:") and len(d1) == 71
    assert d1 != d2  # changing child CSS dependency changes artifact_digest
    assert d1 != m1["source_digest"]


def test_manifest_rejects_invalid_shapes_and_limits():
    unsorted = _sample_manifest()
    unsorted["files"] = list(reversed(unsorted["files"]))
    with pytest.raises(PluginRecordValidationError, match="sorted"):
        validate_artifact_manifest(unsorted)

    non_js_entry = _sample_manifest()
    non_js_entry["entry"] = "assets/candidate-funnel.css"
    with pytest.raises(PluginRecordValidationError, match="js"):
        validate_artifact_manifest(non_js_entry)

    traversal = _sample_manifest()
    traversal["files"][0]["path"] = "../escape.css"
    with pytest.raises(PluginRecordValidationError):
        validate_artifact_manifest(traversal)

    extra_field = {**_sample_manifest(), "extra_key": "nope"}
    with pytest.raises(PluginRecordValidationError):
        validate_artifact_manifest(extra_field)

    oversized_bytes = _sample_manifest()
    oversized_bytes["files"][1]["bytes"] = 9 * 1024 * 1024
    with pytest.raises(PluginRecordValidationError, match="total bytes"):
        validate_artifact_manifest(oversized_bytes)


# ── 2. Canonical persistence lifecycle, CAS, quota & emergency revocation ───

def _run_persistence_lifecycle_assertions(store: Any, clock: _Clock) -> None:
    mf = _sample_manifest()
    expected_digest = compute_artifact_digest(mf)

    prop = store.create_proposal(
        proposal_id="prop-1",
        widget_type="candidate_funnel",
        source_repo="ajoe734/execute-plans",
        source_pr_ref="PR#1202",
        source_commit_sha="ab38c675e422a9f2f695695a45510a21e3252895",
        artifact_manifest=mf,
        required_data_sources=["agora.candidate.members"],
        allowed_interactions=["select_candidate"],
        sensitivity="user_private",
        proposer_id="Antigravity2",
        ci_evidence_refs=["ci://run/1"],
        now=clock.now(),
    )
    assert prop["artifact_digest"] == expected_digest
    assert prop["review_status"] == "submitted"

    # Self-review rejected
    with pytest.raises(PluginRecordValidationError, match="reviewer_id"):
        store.review_proposal(
            "prop-1",
            decision="approved",
            reviewer_id="Antigravity2",
            review_decision_ref="review://self",
            now=clock.now(),
        )

    # Cannot register release before proposal approval
    with pytest.raises(PluginRecordConflictError, match="approved"):
        store.register_release_state(
            proposal_id="prop-1",
            registry_version=_TEST_REG_VERSION,
            registry_checksum=_TEST_REG_CHECKSUM,
            actor_id="release-bot",
            now=clock.now(),
        )

    reviewed = store.review_proposal(
        "prop-1",
        decision="approved",
        reviewer_id="Claude2",
        review_decision_ref="review://claude2/1",
        review_notes="LGTM",
        now=clock.advance(minutes=1),
    )
    assert reviewed["review_status"] == "approved"

    rel = store.register_release_state(
        proposal_id="prop-1",
        registry_version=_TEST_REG_VERSION,
        registry_checksum=_TEST_REG_CHECKSUM,
        actor_id="release-bot",
        initial_state="reviewed",
        now=clock.advance(minutes=1),
    )
    assert rel["state"] == "reviewed" and rel["state_revision"] == 1

    # Duplicate version identity rejected (immutability)
    mf_alt = _sample_manifest(js_label="mutated-js")
    store.create_proposal(
        proposal_id="prop-1-dup",
        widget_type="candidate_funnel",
        source_repo="ajoe734/execute-plans",
        source_pr_ref="PR#1203",
        source_commit_sha="bb38c675e422a9f2f695695a45510a21e3252895",
        artifact_manifest=mf_alt,
        required_data_sources=["agora.candidate.members"],
        allowed_interactions=[],
        sensitivity="user_private",
        proposer_id="Antigravity2",
        now=clock.advance(minutes=1),
    )
    store.review_proposal(
        "prop-1-dup",
        decision="approved",
        reviewer_id="Claude2",
        review_decision_ref="review://claude2/dup",
        now=clock.advance(minutes=1),
    )
    with pytest.raises(PluginRecordConflictError):
        store.register_release_state(
            proposal_id="prop-1-dup",
            registry_version=_TEST_REG_VERSION,
            registry_checksum=_TEST_REG_CHECKSUM,
            actor_id="release-bot",
            now=clock.advance(minutes=1),
        )

    # CAS mismatch fails closed
    with pytest.raises(PluginRecordConflictError, match="state_revision"):
        store.transition_release_state(
            "candidate-funnel-bars",
            "1.0.0",
            target_state="active",
            actor_id="release-bot",
            expected_state_revision=99,
            now=clock.advance(minutes=1),
        )

    # reviewed -> active -> deprecated -> revoked
    active = store.transition_release_state(
        "candidate-funnel-bars",
        "1.0.0",
        target_state="active",
        actor_id="release-bot",
        expected_state_revision=1,
        now=clock.advance(minutes=1),
    )
    assert active["state"] == "active" and active["state_revision"] == 2

    dep = store.transition_release_state(
        "candidate-funnel-bars",
        "1.0.0",
        target_state="deprecated",
        actor_id="release-bot",
        expected_state_revision=2,
        now=clock.advance(minutes=1),
    )
    assert dep["state"] == "deprecated" and dep["state_revision"] == 3

    revoked, changed = store.revoke_release(
        "candidate-funnel-bars",
        "1.0.0",
        actor_id="sec-admin",
        reason_code="PLUGIN_RELEASE_REVOKED",
        revocation_reason="security advisory",
        expected_state_revision=3,
        now=clock.advance(minutes=1),
    )
    assert changed is True and revoked["state"] == "revoked" and revoked["state_revision"] == 4
    audit_before_replay = len(store.list_audit_events(plugin_id="candidate-funnel-bars", plugin_version="1.0.0"))

    # Duplicate revocation is idempotent: no state_revision bump, no new audit row
    replayed, changed_again = store.revoke_release(
        "candidate-funnel-bars",
        "1.0.0",
        actor_id="sec-admin",
        reason_code="PLUGIN_RELEASE_REVOKED",
        revocation_reason="retry",
        now=clock.advance(minutes=1),
    )
    assert changed_again is False
    assert replayed["state_revision"] == 4
    assert len(store.list_audit_events(plugin_id="candidate-funnel-bars", plugin_version="1.0.0")) == audit_before_replay

    # Revoked is terminal: cannot reactivate
    with pytest.raises(PluginRecordConflictError, match="terminal"):
        store.transition_release_state(
            "candidate-funnel-bars",
            "1.0.0",
            target_state="active",
            actor_id="release-bot",
            now=clock.advance(minutes=1),
        )


def test_memory_records_lifecycle_and_emergency_revocation_bypasses_ordinary_quota():
    clock = _Clock()
    store = MemoryPluginRuntimeRecordStore(clock=clock.now)
    _run_persistence_lifecycle_assertions(store, clock)

    # Seed a second release, then exhaust the 100/day ordinary mutation quota
    mf2 = _sample_manifest(plugin_version="1.1.0", js_label="entry-v2")
    _seed_approved_release(store, manifest=mf2, proposal_id="prop-v11", initial_state="active", now=clock.now())
    usage = store.get_daily_quota_usage(clock.now()[:10])
    remaining = PLUGIN_MAX_ORDINARY_MUTATIONS_PER_DAY - usage["ordinary_mutations_count"]
    for i in range(remaining):
        target = "deprecated" if i % 2 == 0 else "active"
        store.transition_release_state(
            "candidate-funnel-bars", "1.1.0", target_state=target, actor_id="release-bot", now=clock.now()
        )
    # 101st ordinary mutation rejected with quota error
    with pytest.raises(PluginRecordQuotaError):
        store.transition_release_state(
            "candidate-funnel-bars", "1.1.0", target_state="deprecated", actor_id="release-bot", now=clock.now()
        )
    # Emergency security revocation MUST still succeed despite exhausted ordinary quota!
    revoked, changed = store.revoke_release(
        "candidate-funnel-bars",
        "1.1.0",
        actor_id="sec-ops",
        revocation_reason="emergency zero-day",
        now=clock.now(),
    )
    assert changed is True and revoked["state"] == "revoked"


def test_memory_records_prune_preserves_revocation_tombstones():
    clock = _Clock()
    store = MemoryPluginRuntimeRecordStore(clock=clock.now)
    mf = _sample_manifest(plugin_version="2.0.0", js_label="entry-v20")
    _seed_approved_release(store, manifest=mf, proposal_id="prop-keep", initial_state="active", now=clock.now())
    store.revoke_release("candidate-funnel-bars", "2.0.0", actor_id="sec-ops", now=clock.now())

    # Rejected proposal becomes prunable after 90 days
    mf_rej = _sample_manifest(plugin_version="2.0.1", js_label="entry-v201")
    store.create_proposal(
        proposal_id="prop-rej",
        widget_type="candidate_funnel",
        source_repo="ajoe734/execute-plans",
        source_pr_ref="PR#1299",
        source_commit_sha="cc38c675e422a9f2f695695a45510a21e3252895",
        artifact_manifest=mf_rej,
        required_data_sources=["agora.candidate.members"],
        allowed_interactions=[],
        sensitivity="user_private",
        proposer_id="Antigravity2",
        now=clock.now(),
    )
    store.review_proposal(
        "prop-rej", decision="rejected", reviewer_id="Claude2", review_decision_ref="review://rej", now=clock.now()
    )

    clock.advance(days=91)
    pruned = store.prune_expired(now=clock.now())
    assert pruned["pruned_proposals"] == 1
    assert pruned["pruned_audit"] >= 1
    assert store.get_proposal("prop-rej") is None
    assert store.get_proposal("prop-keep") is not None
    assert store.get_release_state("candidate-funnel-bars", "2.0.0")["state"] == "revoked"
    # Terminal revocation audit tombstone survives pruning
    remaining_actions = {e["action"] for e in store.list_audit_events(plugin_id="candidate-funnel-bars")}
    assert remaining_actions == {"release_revoked"}


def test_storage_manifest_registers_plugin_records_bounded_with_exact_migration_digest():
    manifest = json.loads(STORAGE_MANIFEST_PATH.read_text(encoding="utf-8"))
    matches = [
        e
        for e in manifest["entries"]
        if "002_agora_plugin_runtime_records" in (e.get("pattern") or "")
    ]
    assert len(matches) == 1
    entry = matches[0]
    assert entry["bound_status"] == "bounded"
    assert entry["migration_spec"]["sha256"] == library_pg.migration_digest(MIGRATION_002_PATH)
    for field in ("cadence", "cap", "growth_per_day", "cleanup", "count_at_hosted_scale", "size"):
        assert entry.get(field), f"missing {field}"


# ── 3. HTTP POST & GET /bff/agora/widget-runtime/status tests ───────────────

def _setup_http_harness(
    monkeypatch, *, tr_store=None, record_store=None, rate_limiter=None, deadline=5.0, registry_pin_resolver=None,
):
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    monkeypatch.setenv("PANTHEON_BFF_TENANT_ID", "pantheon-dev")
    monkeypatch.setenv("PANTHEON_BFF_ALLOWED_TENANTS", "pantheon-dev,tenant-beta")
    clock = _Clock()
    tr = tr_store if tr_store is not None else TradingRoomStore()
    rec = record_store if record_store is not None else MemoryPluginRuntimeRecordStore(clock=clock.now)
    mf, _rel = _seed_approved_release(rec, now=clock.now())
    digest = compute_artifact_digest(mf)
    widget = _make_plugin_widget(manifest=mf, artifact_digest=digest)
    ws, ws_etag = _seed_workspace(tr, widgets=[widget])
    resolver = registry_pin_resolver or _make_registry_pin_resolver(manifest=mf, artifact_digest=digest)
    app = _build_http_app(
        trading_room_store=tr,
        plugin_record_store=rec,
        clock=clock,
        registry_pin_resolver=resolver,
        rate_limiter=rate_limiter,
        execution_deadline_seconds=deadline,
    )
    client = TestClient(app, raise_server_exceptions=False)
    return client, clock, tr, rec, mf, digest, widget, ws, ws_etag


def test_http_post_and_get_authorized_allow_unchanged_and_120s_lease(monkeypatch):
    client, clock, _tr, rec, mf, digest, widget, ws, ws_etag = _setup_http_harness(monkeypatch)
    auth = {"Authorization": "Bearer trader-alice:operator"}

    # POST strict PluginRuntimeStatusRequestV1 -> PluginRuntimeStatusResponseV1
    post_body = {
        "request_version": "1.0",
        "context": {"kind": "workspace", "id": ws["id"], "revision": ws_etag},
        "widget_ids": [widget["widget_id"]],
    }
    resp = client.post("/bff/agora/widget-runtime/status", headers=auth, json=post_body)
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "private, no-store"
    assert resp.headers["etag"].startswith('"plugin-status:')
    data = resp.json()["data"]
    assert list(_response_validator().iter_errors(data)) == []
    assert data["mode"] == "full"
    assert data["checked_at"] == "2026-12-09T06:00:00Z"
    assert data["valid_until"] == "2026-12-09T06:02:00Z"  # exact 120s lease
    assert resp.json()["meta"]["lease_seconds"] == PLUGIN_STATUS_LEASE_SECONDS == 120
    assert data["items"] == [
        {
            "widget_id": widget["widget_id"],
            "plugin_id": mf["plugin_id"],
            "plugin_version": mf["plugin_version"],
            "artifact_digest": digest,
            "host_api_version": CURRENT_PLUGIN_HOST_API_VERSION,
            "decision": "allow",
            "reason_code": None,
        }
    ]

    # Replay with known_status_revision -> HTTP 200 mode="unchanged" (never 304) with no items
    clock.advance(seconds=30)
    unchanged = client.post(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        json={**post_body, "known_status_revision": data["status_revision"]},
    )
    assert unchanged.status_code == 200, unchanged.text
    udata = unchanged.json()["data"]
    assert list(_response_validator().iter_errors(udata)) == []
    assert udata["mode"] == "unchanged"
    assert "items" not in udata
    assert udata["status_revision"] == data["status_revision"]
    assert udata["checked_at"] == "2026-12-09T06:00:30Z"
    assert udata["valid_until"] == "2026-12-09T06:02:30Z"

    # GET returns manifest identity, registry_release, revocation state, issued_at, lease_seconds=120
    get_resp = client.get(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        params={
            "context_kind": "workspace",
            "context_id": ws["id"],
            "context_revision": ws_etag,
            "widget_ids": widget["widget_id"],
        },
    )
    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.headers["cache-control"] == "private, no-store"
    gdata = get_resp.json()["data"]
    assert gdata["issued_at"] == "2026-12-09T06:00:30Z"
    assert gdata["lease_seconds"] == 120
    assert gdata["registry_release"] == {"registry_version": _TEST_REG_VERSION, "registry_checksum": _TEST_REG_CHECKSUM}
    item = gdata["items"][0]
    assert item["artifact_manifest"] == mf
    assert item["revocation"]["revoked"] is False
    assert item["revocation"]["state"] == "active"

    # Status polling is strictly read-only: zero new audit records created
    assert len(rec.list_audit_events()) == 3  # submitted + reviewed + activated from setup only


@pytest.mark.parametrize(
    "approval_override",
    [
        pytest.param({}, id="approved-older"),
        pytest.param({"plugin_version": "1.0.1"}, id="unapproved-version"),
        pytest.param({"artifact_digest": _sha("different-artifact")}, id="wrong-digest"),
        pytest.param({"host_api_version": "1.1.0"}, id="wrong-host-api"),
    ],
)
def test_http_registry_approved_versions(monkeypatch, approval_override):
    current = _sample_manifest(plugin_version="1.1.0")
    digest = compute_artifact_digest(current)
    resolver = _make_registry_pin_resolver(manifest=current, artifact_digest=digest)
    entries, _ = resolver(_TEST_REG_VERSION, _TEST_REG_CHECKSUM)
    desc = entries["candidate_funnel"]["plugin"]
    current_widget = _make_plugin_widget(widget_id="w-current", manifest=current, artifact_digest=digest)
    client, clock, tr, rec, _, _, older_widget, *_ = _setup_http_harness(monkeypatch, registry_pin_resolver=resolver)
    desc["approved_versions"] = [
        {key: widget["plugin"][key] for key in ("plugin_version", "artifact_digest", "host_api_version")}
        for widget in (current_widget, older_widget)
    ]
    # Change only the Registry. Both widgets still match their dependency pins and active records.
    desc["approved_versions"][1].update(approval_override)
    assert not wr.plugin_pin_errors(current_widget["plugin"], desc)
    assert bool(wr.plugin_pin_errors(older_widget["plugin"], desc)) == bool(approval_override)

    _seed_approved_release(rec, manifest=current, proposal_id="prop-current", now=clock.now())
    ws, etag = _seed_workspace(tr, widgets=[older_widget, current_widget])
    response = client.post(
        "/bff/agora/widget-runtime/status",
        headers={"Authorization": "Bearer trader-alice:operator"},
        json={
            "request_version": "1.0",
            "context": {"kind": "workspace", "id": ws["id"], "revision": etag},
            "widget_ids": [older_widget["widget_id"], current_widget["widget_id"]],
        },
    )
    assert response.status_code == 200, response.text
    items = {item["widget_id"]: item for item in response.json()["data"]["items"]}
    for widget in (current_widget, older_widget):
        item = items[widget["widget_id"]]
        assert item["plugin_version"] == widget["plugin"]["plugin_version"]
        assert item["artifact_digest"] == widget["plugin"]["artifact_digest"]
        blocked = widget is older_widget and bool(approval_override)
        assert (item["decision"], item["reason_code"]) == (
            ("blocked_incompatible", "REGISTRY_MISMATCH") if blocked else ("allow", None)
        )


def test_http_auth_context_masking_revision_conflict_validation_and_oversize(monkeypatch):
    client, _clock, _tr, _rec, _mf, _digest, widget, ws, ws_etag = _setup_http_harness(monkeypatch)

    # 401 unauthenticated
    assert client.post("/bff/agora/widget-runtime/status", json={}).status_code == 401
    assert client.get("/bff/agora/widget-runtime/status").status_code == 401

    # 403 cross-tenant header
    cross_tenant = client.get(
        "/bff/agora/widget-runtime/status",
        headers={"Authorization": "Bearer trader-alice:operator", "X-Tenant-Id": "tenant-evil"},
        params={"context_kind": "workspace", "context_id": ws["id"], "context_revision": ws_etag},
    )
    assert cross_tenant.status_code == 403

    # 404 unauthorized other user (private context masked as 404, not 403)
    other_user = client.post(
        "/bff/agora/widget-runtime/status",
        headers={"Authorization": "Bearer trader-mallory:operator"},
        json={
            "request_version": "1.0",
            "context": {"kind": "workspace", "id": ws["id"], "revision": ws_etag},
            "widget_ids": [widget["widget_id"]],
        },
    )
    assert other_user.status_code == 404
    assert other_user.json()["error"]["details"]["reason"] == "plugin_status_context_not_found"

    # 409 stale context revision
    stale = client.post(
        "/bff/agora/widget-runtime/status",
        headers={"Authorization": "Bearer trader-alice:operator"},
        json={
            "request_version": "1.0",
            "context": {"kind": "workspace", "id": ws["id"], "revision": '"tr-workspace:ws-1:v0:deadbeef"'},
            "widget_ids": [widget["widget_id"]],
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["details"]["reason"] == "plugin_status_context_changed"

    # 422 extra body field (forged tenant/release override)
    forged = client.post(
        "/bff/agora/widget-runtime/status",
        headers={"Authorization": "Bearer trader-alice:operator"},
        json={
            "request_version": "1.0",
            "context": {"kind": "workspace", "id": ws["id"], "revision": ws_etag},
            "widget_ids": [widget["widget_id"]],
            "tenant_id": "other-tenant",
        },
    )
    assert forged.status_code == 422
    assert forged.json()["error"]["details"]["reason"] == "plugin_status_invalid_request"

    # 422 GET missing context params
    missing_ctx = client.get(
        "/bff/agora/widget-runtime/status",
        headers={"Authorization": "Bearer trader-alice:operator"},
    )
    assert missing_ctx.status_code == 422
    assert missing_ctx.json()["error"]["details"]["reason"] == "plugin_status_invalid_request"

    # 413 oversized request (> 32 KiB)
    huge_payload = '{"request_version":"1.0","pad":"' + ("x" * 33_000) + '"}'
    oversize = client.post(
        "/bff/agora/widget-runtime/status",
        headers={"Authorization": "Bearer trader-alice:operator", "Content-Type": "application/json"},
        content=huge_payload.encode("utf-8"),
    )
    assert oversize.status_code == 413
    assert oversize.json()["error"]["details"]["reason"] == "plugin_status_request_too_large"


def test_http_plugin_revocation_and_deprecation_invalidate_known_revision(monkeypatch):
    client, clock, _tr, rec, _mf, _digest, widget, ws, ws_etag = _setup_http_harness(monkeypatch)
    auth = {"Authorization": "Bearer trader-alice:operator"}
    body = {
        "request_version": "1.0",
        "context": {"kind": "workspace", "id": ws["id"], "revision": ws_etag},
        "widget_ids": [widget["widget_id"]],
    }
    first = client.post("/bff/agora/widget-runtime/status", headers=auth, json=body).json()["data"]
    assert first["items"][0]["decision"] == "allow"

    # Deprecate -> allow_deprecated + DEPRECATED_RELEASE
    rec.transition_release_state(
        "candidate-funnel-bars", "1.0.0", target_state="deprecated", actor_id="release-bot", now=clock.advance(seconds=5)
    )
    dep = client.post(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        json={**body, "known_status_revision": first["status_revision"]},
    ).json()["data"]
    assert dep["mode"] == "full"
    assert dep["items"][0]["decision"] == "allow_deprecated"
    assert dep["items"][0]["reason_code"] == "DEPRECATED_RELEASE"

    # Revoke -> blocked_revoked + PLUGIN_RELEASE_REVOKED (invalidates previous known_status_revision)
    rec.revoke_release(
        "candidate-funnel-bars", "1.0.0", actor_id="sec-ops", revocation_reason="compromised", now=clock.advance(seconds=5)
    )
    rev = client.post(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        json={**body, "known_status_revision": dep["status_revision"]},
    ).json()["data"]
    assert rev["mode"] == "full"
    assert rev["items"][0]["decision"] == "blocked_revoked"
    assert rev["items"][0]["reason_code"] == "PLUGIN_RELEASE_REVOKED"


def test_http_library_tombstone_vs_unlisted_and_library_preview_context(monkeypatch):
    client, _clock, tr, _rec, _mf, _digest, widget, ws, ws_etag = _setup_http_harness(monkeypatch)
    _seed_library_installation(tr, workspace_id=ws["id"], widget=widget, publication_state="published")
    auth = {"Authorization": "Bearer trader-alice:operator"}
    body = {
        "request_version": "1.0",
        "context": {"kind": "workspace", "id": ws["id"], "revision": ws_etag},
        "widget_ids": [widget["widget_id"]],
    }

    # Published Library release -> allow
    ok = client.post("/bff/agora/widget-runtime/status", headers=auth, json=body).json()["data"]
    assert ok["items"][0]["decision"] == "allow"

    # Unlisted Library release -> retains existing installed execution (allow)
    _set_library_release_state(tr, tenant_id="pantheon-dev", release_id="librel_plugin_1", state="unlisted")
    unlisted = client.post("/bff/agora/widget-runtime/status", headers=auth, json=body).json()["data"]
    assert unlisted["items"][0]["decision"] == "allow"

    # Revoked Library release -> immediately blocked_revoked + LIBRARY_RELEASE_REVOKED (client never sent release_id!)
    _set_library_release_state(tr, tenant_id="pantheon-dev", release_id="librel_plugin_1", state="revoked")
    revoked = client.post("/bff/agora/widget-runtime/status", headers=auth, json=body).json()["data"]
    assert revoked["items"][0]["decision"] == "blocked_revoked"
    assert revoked["items"][0]["reason_code"] == "LIBRARY_RELEASE_REVOKED"

    # GET also exposes library_revoked=True
    get_rev = client.get(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        params={
            "context_kind": "workspace",
            "context_id": ws["id"],
            "context_revision": ws_etag,
            "widget_ids": widget["widget_id"],
        },
    ).json()["data"]
    assert get_rev["items"][0]["decision"] == "blocked_revoked"
    assert get_rev["items"][0]["revocation"]["library_revoked"] is True

    # GET library_release context directly
    repo, uow_factory = _library_repo_and_uow(tr)
    with uow_factory():
        rel_row = repo.get_release("librel_plugin_1")
    assert rel_row is not None
    rel_etag = f'"lib-release:librel_plugin_1:{rel_row["content_sha256"][:12]}"'
    get_lib = client.get(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        params={"context_kind": "library_release", "context_id": "librel_plugin_1", "context_revision": rel_etag},
    )
    assert get_lib.status_code == 200, get_lib.text
    assert get_lib.json()["data"]["items"][0]["reason_code"] == "LIBRARY_RELEASE_REVOKED"

    # Library preview as canonical workspace_proposal also consults Library tombstone
    _prop_rec, prop_etag = _seed_library_preview_proposal(
        tr,
        preview_id="libprev_test_1",
        workspace_id=ws["id"],
        asset_id="liba_plugin_1",
        release_id="librel_plugin_1",
        revision_id="librv_plugin_1",
    )
    prev_resp = client.post(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        json={
            "request_version": "1.0",
            "context": {"kind": "workspace_proposal", "id": "libprev_test_1", "revision": prop_etag},
            "widget_ids": [widget["widget_id"]],
        },
    )
    assert prev_resp.status_code == 200, prev_resp.text
    assert prev_resp.json()["data"]["items"][0]["decision"] == "blocked_revoked"
    assert prev_resp.json()["data"]["items"][0]["reason_code"] == "LIBRARY_RELEASE_REVOKED"


def test_http_widget_revision_proposal_and_real_registry_v2_mismatch_and_host_api(monkeypatch):
    client, _clock, tr, rec, mf, digest, widget, ws, _ws_etag = _setup_http_harness(monkeypatch)
    auth = {"Authorization": "Bearer trader-alice:operator"}

    # Widget revision proposal with real widget_registry.v2 pin (v2 has 0 plugins -> REGISTRY_MISMATCH)
    v2_checksum = wr.registry_file_checksum("widget_registry.v2")
    bad_widget = _make_plugin_widget(
        widget_id="w-v2-bad",
        manifest=mf,
        artifact_digest=digest,
        reg_version="widget_registry.v2",
        reg_checksum=v2_checksum,
    )
    rev_prop = {
        "id": "wrp-1",
        "workspaceId": ws["id"],
        "widgetId": "w-v2-bad",
        "status": "preview",
        "proposedWidget": bad_widget,
    }
    tr.upsert_widget_revision_proposal(rev_prop, tenant_id="pantheon-dev", user_id="trader-alice")
    rp_etag = _revision_proposal_etag(rev_prop)
    resp = client.post(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        json={
            "request_version": "1.0",
            "context": {"kind": "widget_revision_proposal", "id": "wrp-1", "revision": rp_etag},
            "widget_ids": ["w-v2-bad"],
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["items"][0]["decision"] == "blocked_incompatible"
    assert resp.json()["data"]["items"][0]["reason_code"] == "REGISTRY_MISMATCH"

    # Unsupported host API version ("1.1.0" != exact "1.0.0") -> HOST_API_UNSUPPORTED
    mf_v2_abi = _sample_manifest(plugin_version="2.0.0", host_api_version="1.1.0", js_label="abi-1-1")
    digest_v2 = compute_artifact_digest(mf_v2_abi)
    _seed_approved_release(rec, manifest=mf_v2_abi, proposal_id="prop-abi-11", initial_state="active")
    w_abi = _make_plugin_widget(widget_id="w-abi", manifest=mf_v2_abi, artifact_digest=digest_v2)
    ws2, ws2_etag = _seed_workspace(tr, workspace_id="ws-abi", widgets=[w_abi])
    app2 = _build_http_app(
        trading_room_store=tr,
        plugin_record_store=rec,
        clock=_Clock(),
        registry_pin_resolver=_make_registry_pin_resolver(manifest=mf_v2_abi, artifact_digest=digest_v2),
    )
    c2 = TestClient(app2, raise_server_exceptions=False)
    r2 = c2.post(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        json={
            "request_version": "1.0",
            "context": {"kind": "workspace", "id": ws2["id"], "revision": ws2_etag},
            "widget_ids": ["w-abi"],
        },
    )
    assert r2.status_code == 200
    assert r2.json()["data"]["items"][0]["decision"] == "blocked_incompatible"
    assert r2.json()["data"]["items"][0]["reason_code"] == "HOST_API_UNSUPPORTED"


def test_http_fail_closed_on_missing_authority_backend_error_and_rate_limit(monkeypatch):
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    monkeypatch.setenv("PANTHEON_BFF_TENANT_ID", "pantheon-dev")
    clock = _Clock()
    tr = TradingRoomStore()
    mf = _sample_manifest()
    digest = compute_artifact_digest(mf)
    widget = _make_plugin_widget(manifest=mf, artifact_digest=digest)
    ws, ws_etag = _seed_workspace(tr, widgets=[widget])
    auth = {"Authorization": "Bearer trader-alice:operator"}
    body = {
        "request_version": "1.0",
        "context": {"kind": "workspace", "id": ws["id"], "revision": ws_etag},
        "widget_ids": [widget["widget_id"]],
    }

    # Missing plugin_record_store authority -> 503 fail closed
    app_no_authority = _build_http_app(trading_room_store=tr, plugin_record_store=None, clock=clock)
    c_no = TestClient(app_no_authority, raise_server_exceptions=False)
    r_no = c_no.post("/bff/agora/widget-runtime/status", headers=auth, json=body)
    assert r_no.status_code == 503
    assert r_no.json()["error"]["details"]["reason"] == "plugin_status_authority_unavailable"
    g_no = c_no.get(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        params={"context_kind": "workspace", "context_id": ws["id"], "context_revision": ws_etag},
    )
    assert g_no.status_code == 503

    # Failing plugin_record_store -> 503 fail closed
    class _BrokenStore:
        def get_release_states(self, keys):
            raise RuntimeError("db connection lost")

    app_broken = _build_http_app(trading_room_store=tr, plugin_record_store=_BrokenStore(), clock=clock)
    r_broken = TestClient(app_broken, raise_server_exceptions=False).post(
        "/bff/agora/widget-runtime/status", headers=auth, json=body
    )
    assert r_broken.status_code == 503
    assert r_broken.json()["error"]["details"]["reason"] == "plugin_status_authority_unavailable"

    # Slow authority exceeding execution deadline -> 503 fail closed
    class _SlowStore:
        def get_release_states(self, keys):
            time.sleep(0.25)
            return {}

    app_slow = _build_http_app(
        trading_room_store=tr, plugin_record_store=_SlowStore(), clock=clock, execution_deadline_seconds=0.05
    )
    r_slow = TestClient(app_slow, raise_server_exceptions=False).post(
        "/bff/agora/widget-runtime/status", headers=auth, json=body
    )
    assert r_slow.status_code == 503
    assert r_slow.json()["error"]["details"]["reason"] == "plugin_status_authority_unavailable"

    # Failing LibraryRepository -> 503 fail closed (library_lifecycle_authority)
    class _BrokenLibraryRepo:
        def list_installations_for_user(self, tenant_id, user_id):
            raise RuntimeError("library repo unavailable")

    app_broken_lib = _build_http_app(
        trading_room_store=tr,
        plugin_record_store=MemoryPluginRuntimeRecordStore(clock=clock.now),
        clock=clock,
        library_repository=_BrokenLibraryRepo(),
    )
    r_broken_lib = TestClient(app_broken_lib, raise_server_exceptions=False).post(
        "/bff/agora/widget-runtime/status", headers=auth, json=body
    )
    assert r_broken_lib.status_code == 503
    assert r_broken_lib.json()["error"]["details"]["reason"] == "plugin_status_authority_unavailable"
    assert r_broken_lib.json()["error"]["details"]["precondition_failed"] == "library_lifecycle_authority"

    # Service resolves MemoryLibraryRepository for in-memory TradingRoomStore without retired library_read
    svc = WidgetRuntimeStatusService(
        trading_room_store=tr,
        plugin_record_store=MemoryPluginRuntimeRecordStore(clock=clock.now),
        utc_now=clock.now,
    )
    resolved_repo, _uow = svc._resolve_library_access(tr)
    assert isinstance(resolved_repo, MemoryLibraryRepository)
    assert not hasattr(tr, "library_read")
    assert not hasattr(tr, "library_commit")

    # Rate limiter -> 429 with Retry-After header
    limiter = PluginStatusRateLimiter(limit=2, window_seconds=3600)
    client, _c, _tr2, _rec2, _mf2, _d2, w2, ws2, ws2_etag = _setup_http_harness(monkeypatch, rate_limiter=limiter)
    req2 = {
        "request_version": "1.0",
        "context": {"kind": "workspace", "id": ws2["id"], "revision": ws2_etag},
        "widget_ids": [w2["widget_id"]],
    }
    assert client.post("/bff/agora/widget-runtime/status", headers=auth, json=req2).status_code == 200
    assert client.post("/bff/agora/widget-runtime/status", headers=auth, json=req2).status_code == 200
    r429 = client.post("/bff/agora/widget-runtime/status", headers=auth, json=req2)
    assert r429.status_code == 429
    assert r429.json()["error"]["details"]["reason"] == "plugin_status_rate_limited"
    assert int(r429.headers.get("retry-after", "0")) >= 1


# ── 4. Real PostgreSQL 16 proof (runs when TEST_DATABASE_URL is set) ────────

@requires_pg
def test_postgres_migration_002_idempotent_lifecycle_quota_and_http_e2e(monkeypatch):
    import psycopg

    schema = f"agora_wp7_{uuid.uuid4().hex[:12]}"
    clock = _Clock()

    # Double boot proves idempotency and exact migration 002 ledger recording
    pg_tr = PostgresTradingRoomStore(dsn=TEST_PG_DSN, schema=schema)
    pg_rec = PostgresPluginRuntimeRecordStore(dsn=TEST_PG_DSN, schema=schema, clock=clock.now)
    PostgresPluginRuntimeRecordStore(dsn=TEST_PG_DSN, schema=schema, clock=clock.now)

    with psycopg.connect(TEST_PG_DSN) as conn:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (schema,)
            ).fetchall()
        }
        assert {
            "widget_plugin_proposals",
            "widget_plugin_release_state",
            "widget_plugin_release_audit",
            "widget_plugin_mutation_quota",
        } <= tables
        ledger = dict(
            conn.execute(f'SELECT version, sha256 FROM "{schema}".trading_room_schema_migrations').fetchall()
        )
        assert ledger["002_agora_plugin_runtime_records.sql"].strip() == library_pg.migration_digest(
            MIGRATION_002_PATH
        )

    # Full proposal -> review -> release -> CAS -> deprecation -> idempotent revocation lifecycle on PG16
    _run_persistence_lifecycle_assertions(pg_rec, clock)

    # Seed an active plugin v1.2.0 and test end-to-end HTTP over real PG16 (both trading_room + plugin stores)
    mf12 = _sample_manifest(plugin_version="1.2.0", js_label="pg16-v12")
    digest12 = compute_artifact_digest(mf12)
    _seed_approved_release(pg_rec, manifest=mf12, proposal_id="prop-pg16-12", initial_state="active", now=clock.now())
    widget12 = _make_plugin_widget(widget_id="w-pg16-1", manifest=mf12, artifact_digest=digest12)
    ws, ws_etag = _seed_workspace(pg_tr, workspace_id="ws-pg16", widgets=[widget12])
    _seed_library_installation(
        pg_tr,
        workspace_id="ws-pg16",
        widget=widget12,
        asset_id="liba_pg16",
        revision_id="librv_pg16",
        release_id="librel_pg16",
        installation_id="libins_pg16",
        publication_state="published",
    )

    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    monkeypatch.setenv("PANTHEON_BFF_TENANT_ID", "pantheon-dev")
    app = _build_http_app(
        trading_room_store=pg_tr,
        plugin_record_store=pg_rec,
        clock=clock,
        registry_pin_resolver=_make_registry_pin_resolver(manifest=mf12, artifact_digest=digest12),
    )
    client = TestClient(app, raise_server_exceptions=False)
    auth = {"Authorization": "Bearer trader-alice:operator"}

    # Active -> allow on both POST and GET
    post_ok = client.post(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        json={
            "request_version": "1.0",
            "context": {"kind": "workspace", "id": ws["id"], "revision": ws_etag},
            "widget_ids": ["w-pg16-1"],
        },
    )
    assert post_ok.status_code == 200, post_ok.text
    assert post_ok.json()["data"]["items"][0]["decision"] == "allow"

    # Library tombstone in PG16 immediately blocks execution
    _set_library_release_state(pg_tr, tenant_id="pantheon-dev", release_id="librel_pg16", state="revoked")
    post_lib_rev = client.post(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        json={
            "request_version": "1.0",
            "context": {"kind": "workspace", "id": ws["id"], "revision": ws_etag},
            "widget_ids": ["w-pg16-1"],
        },
    )
    assert post_lib_rev.status_code == 200
    assert post_lib_rev.json()["data"]["items"][0]["decision"] == "blocked_revoked"
    assert post_lib_rev.json()["data"]["items"][0]["reason_code"] == "LIBRARY_RELEASE_REVOKED"

    # GET library_release context directly on real PG16 via PostgresLibraryRepository + UoW
    pg_repo, pg_uow_factory = _library_repo_and_uow(pg_tr)
    with pg_uow_factory():
        pg_rel_row = pg_repo.get_release("librel_pg16")
    assert pg_rel_row is not None
    pg_rel_etag = f'"lib-release:librel_pg16:{pg_rel_row["content_sha256"][:12]}"'
    get_pg_lib = client.get(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        params={"context_kind": "library_release", "context_id": "librel_pg16", "context_revision": pg_rel_etag},
    )
    assert get_pg_lib.status_code == 200, get_pg_lib.text
    assert get_pg_lib.json()["data"]["items"][0]["decision"] == "blocked_revoked"
    assert get_pg_lib.json()["data"]["items"][0]["reason_code"] == "LIBRARY_RELEASE_REVOKED"

    # Library preview canonical workspace_proposal on real PG16 consults Library revision & tombstone
    _pg_prop_rec, pg_prop_etag = _seed_library_preview_proposal(
        pg_tr,
        preview_id="libprev_pg16_1",
        workspace_id=ws["id"],
        asset_id="liba_pg16",
        release_id="librel_pg16",
        revision_id="librv_pg16",
    )
    prev_pg_resp = client.post(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        json={
            "request_version": "1.0",
            "context": {"kind": "workspace_proposal", "id": "libprev_pg16_1", "revision": pg_prop_etag},
            "widget_ids": ["w-pg16-1"],
        },
    )
    assert prev_pg_resp.status_code == 200, prev_pg_resp.text
    assert prev_pg_resp.json()["data"]["items"][0]["decision"] == "blocked_revoked"
    assert prev_pg_resp.json()["data"]["items"][0]["reason_code"] == "LIBRARY_RELEASE_REVOKED"

    # Verify PostgresLibraryRepository is selected for PostgresTradingRoomStore and retired methods stay absent
    pg_svc = WidgetRuntimeStatusService(
        trading_room_store=pg_tr,
        plugin_record_store=pg_rec,
        utc_now=clock.now,
    )
    pg_resolved_repo, _pg_uow = pg_svc._resolve_library_access(pg_tr)
    assert isinstance(pg_resolved_repo, PostgresLibraryRepository)
    assert not hasattr(pg_tr, "library_read")
    assert not hasattr(pg_tr, "library_commit")

    # Plugin revocation in PG16 even when ordinary daily quota is exhausted
    with psycopg.connect(TEST_PG_DSN) as conn:
        conn.execute(
            f'UPDATE "{schema}".widget_plugin_mutation_quota SET ordinary_mutations_count = %s WHERE utc_day = %s',
            (PLUGIN_MAX_ORDINARY_MUTATIONS_PER_DAY, clock.now()[:10]),
        )
    with pytest.raises(PluginRecordQuotaError):
        pg_rec.transition_release_state(
            "candidate-funnel-bars", "1.2.0", target_state="deprecated", actor_id="release-bot", now=clock.now()
        )
    rev, changed = pg_rec.revoke_release(
        "candidate-funnel-bars", "1.2.0", actor_id="sec-ops", revocation_reason="pg16-emergency", now=clock.now()
    )
    assert changed is True and rev["state"] == "revoked"
    get_rev = client.get(
        "/bff/agora/widget-runtime/status",
        headers=auth,
        params={
            "context_kind": "workspace",
            "context_id": ws["id"],
            "context_revision": ws_etag,
            "widget_ids": "w-pg16-1",
        },
    )
    assert get_rev.status_code == 200
    assert get_rev.json()["data"]["items"][0]["decision"] == "blocked_revoked"
    assert get_rev.json()["data"]["items"][0]["reason_code"] == "PLUGIN_RELEASE_REVOKED"
    assert get_rev.json()["data"]["lease_seconds"] == 120

    # Migration digest drift fails closed on next boot
    with psycopg.connect(TEST_PG_DSN) as conn:
        conn.execute(
            f'UPDATE "{schema}".trading_room_schema_migrations SET sha256 = repeat(\'0\', 64) '
            "WHERE version = '002_agora_plugin_runtime_records.sql'"
        )
    with pytest.raises(library_pg.MigrationDigestMismatch):
        PostgresPluginRuntimeRecordStore(dsn=TEST_PG_DSN, schema=schema)
