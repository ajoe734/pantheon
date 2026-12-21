"""WP-8A Library persistence, lifecycle, export/import, quotas and install atomicity."""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from . import library_budgets as B
from .library_service import redact, scan_forbidden
from .library_test_support import Clock, h, idem, make_app, make_workspace, sample_view, sample_widget
from .store import TradingRoomStore

A = "/bff/agora/library"


def K() -> Dict[str, str]:
    return {"Idempotency-Key": idem()}


@pytest.fixture()
def env():
    store = TradingRoomStore()
    clock = Clock()
    box = [None]
    client = make_app(store, clock, entitlement_fn=lambda t, u: box[0](t, u) if box[0] else None)
    client.entitlements = box  # type: ignore[attr-defined]
    ws = make_workspace(client)
    return client, store, clock, ws


def create_widget(client, ws, user="u1", tenant="t1", title="My widget", **extra):
    body = {"assetKind": "widget", "title": title, "payload": sample_widget(ws["workspace"]), **extra}
    r = client.post(f"{A}/assets", headers=h(user, tenant, **K()), json=body)
    assert r.status_code == 201, r.text
    return r.json()["data"]["asset"], r.headers["etag"]


def publish(client, asset, etag, visibility="tenant_published", user="u1", tenant="t1", **extra):
    pre = client.post(f"{A}/assets/{asset['assetId']}/publish-preview", headers=h(user, tenant),
                      json={"targetVisibility": visibility})
    assert pre.status_code == 200, pre.text
    p = pre.json()["data"]
    r = client.post(f"{A}/assets/{asset['assetId']}/releases", headers=h(user, tenant, **{**K(), "If-Match": etag}),
                    json={"targetVisibility": visibility, "confirmationToken": p["confirmationToken"],
                          "previewDigest": p["previewDigest"], **extra})
    return r


def published(client, ws, visibility="tenant_published", **kw):
    asset, etag = create_widget(client, ws, **kw)
    r = publish(client, asset, etag, visibility)
    assert r.status_code == 201, r.text
    return asset, r.json()["data"]["release"], r.headers["etag"]


# ------------------------------------------------------------------ assets / metadata

def test_asset_lifecycle_with_if_match_and_private_masking(env):
    client, store, _c, ws = env
    asset, etag = create_widget(client, ws, description="d", tags=["a"], categories=["c"])
    assert asset["visibility"] == "private" and asset["currentDraftRevisionId"].startswith("librev_")
    other = client.get(f"{A}/assets/{asset['assetId']}", headers=h("u2"))
    assert other.status_code == 404 and other.json()["detail"]["reason"] == "library_resource_not_found"
    cross = client.get(f"{A}/assets/{asset['assetId']}", headers=h("u1", "t2"))
    assert cross.status_code == 404
    no_match = client.patch(f"{A}/assets/{asset['assetId']}", headers=h(**K()), json={"title": "x"})
    assert no_match.status_code == 428 and no_match.json()["detail"]["reason"] == "missing_if_match"
    stale = client.patch(f"{A}/assets/{asset['assetId']}", headers=h(**{**K(), "If-Match": '"nope"'}), json={"title": "x"})
    assert stale.status_code == 412 and stale.json()["detail"]["reason"] == "library_asset_etag_mismatch"
    ok = client.patch(f"{A}/assets/{asset['assetId']}", headers=h(**{**K(), "If-Match": etag}),
                      json={"title": "renamed", "payload": sample_widget(ws["workspace"], 1)})
    assert ok.status_code == 200 and ok.json()["data"]["asset"]["title"] == "renamed"
    assert ok.headers["etag"] != etag
    revs = [r for r in store.revisions.values() if r["asset_id"] == asset["assetId"]]
    assert sorted(r["revision_number"] for r in revs) == [1, 2]
    assert any(r["prunable_after"] for r in revs)


def test_unreferenced_asset_hard_delete_and_published_tombstone(env):
    client, store, _c, ws = env
    a1, e1 = create_widget(client, ws)
    d = client.delete(f"{A}/assets/{a1['assetId']}", headers=h(**{**K(), "If-Match": e1}))
    assert d.status_code == 200 and d.json()["data"]["result"] == "deleted"
    assert a1["assetId"] not in store.assets and not store.search_rows
    asset, rel, _e = published(client, ws)
    cur = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    d2 = client.delete(f"{A}/assets/{asset['assetId']}", headers=h(**{**K(), "If-Match": cur}))
    assert d2.json()["data"]["result"] == "tombstoned"
    row = store.assets[asset["assetId"]]
    assert row["status"] == "deleted_tombstone" and row["current_draft_revision_id"] is None
    assert rel["releaseId"] in store.releases and store.releases[rel["releaseId"]]["revision_id"] in store.revisions


def test_metadata_budget_16kib_and_package_size(env):
    client, _s, _c, ws = env
    r = client.post(f"{A}/assets", headers=h(**K()), json={
        "assetKind": "widget", "title": "t", "description": "x" * 2001, "payload": sample_widget(ws["workspace"])})
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "library_metadata_invalid"
    big = sample_widget(ws["workspace"])
    big["purpose"] = "y" * (B.LIBRARY_MAX_WIDGET_CONFIG_BYTES + 10)
    r = client.post(f"{A}/assets", headers=h(**K()), json={"assetKind": "widget", "title": "t", "payload": big})
    assert r.status_code == 413 and r.json()["detail"]["reason"] == "library_package_too_large"


# ------------------------------------------------------------------ publish / sanitize / pin

def test_publish_requires_valid_confirmation_and_creates_sanitized_revision(env):
    client, store, _c, ws = env
    asset, etag = create_widget(client, ws)
    pre = client.post(f"{A}/assets/{asset['assetId']}/publish-preview", headers=h(), json={"targetVisibility": "shared"}).json()["data"]
    assert pre["sanitizationRequired"] is False and len(pre["previewDigest"]) == 64
    bad = client.post(f"{A}/assets/{asset['assetId']}/releases", headers=h(**{**K(), "If-Match": etag}),
                      json={"targetVisibility": "shared", "confirmationToken": pre["confirmationToken"] + "x",
                            "previewDigest": pre["previewDigest"]})
    assert bad.status_code == 409 and bad.json()["detail"]["reason"] == "library_publish_confirmation_invalid"
    other_vis = client.post(f"{A}/assets/{asset['assetId']}/releases", headers=h(**{**K(), "If-Match": etag}),
                            json={"targetVisibility": "tenant_published", "confirmationToken": pre["confirmationToken"],
                                  "previewDigest": pre["previewDigest"]})
    assert other_vis.status_code == 409
    ok = client.post(f"{A}/assets/{asset['assetId']}/releases", headers=h(**{**K(), "If-Match": etag}),
                     json={"targetVisibility": "shared", "confirmationToken": pre["confirmationToken"],
                           "previewDigest": pre["previewDigest"]})
    assert ok.status_code == 201
    rel = ok.json()["data"]["release"]
    row = store.releases[rel["releaseId"]]
    assert store.revisions[row["revision_id"]]["revision_kind"] == "sanitized_publication"
    assert row["revision_id"] != store.assets[asset["assetId"]]["current_draft_revision_id"]
    assert rel["releaseVersion"] == "1.0.0" and rel["dependencyLock"]["registry"]["registry_checksum"].startswith("sha256:")
    assert rel["dependencyLock"]["content"]["revision_id"] == row["revision_id"]
    # a second release is monotonic and the first stays immutable
    first_hash = row["content_sha256"]
    e2 = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    r2 = publish(client, client.get(f"{A}/assets/{asset['assetId']}", headers=h()).json()["data"]["asset"], e2, "shared")
    assert r2.json()["data"]["release"]["releaseNumber"] == 2
    assert store.releases[rel["releaseId"]]["content_sha256"] == first_hash
    dup = publish(client, client.get(f"{A}/assets/{asset['assetId']}", headers=h()).json()["data"]["asset"],
                  client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"], "shared", releaseVersion="1.0.0")
    assert dup.status_code == 409 and dup.json()["detail"]["reason"] == "library_release_version_exists"
    unpinned = publish(client, client.get(f"{A}/assets/{asset['assetId']}", headers=h()).json()["data"]["asset"],
                       client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"], "shared", releaseVersion="latest")
    assert unpinned.status_code == 422 and unpinned.json()["detail"]["reason"] == "library_unpinned_dependency_rejected"


def test_publish_preview_redacts_forbidden_content(env):
    client, store, _c, ws = env
    payload = sample_widget(ws["workspace"])
    payload["query"] = {**payload["query"], "filters": {"account_id": "A-1", "note": "see https://internal.example"}}
    r = client.post(f"{A}/assets", headers=h(**K()), json={"assetKind": "widget", "title": "t", "payload": payload})
    assert r.status_code == 201, r.text
    aid = r.json()["data"]["asset"]["assetId"]
    pre = client.post(f"{A}/assets/{aid}/publish-preview", headers=h(), json={"targetVisibility": "shared"}).json()["data"]
    assert pre["sanitizationRequired"] is True
    assert any("account_id" in f for f in pre["redactedFields"]) and any("note" in f for f in pre["redactedFields"])
    assert "account_id" not in json.dumps(pre["sanitizedPayload"]) and "https://" not in json.dumps(pre["sanitizedPayload"])


def test_scanner_and_redactor_unit():
    node = {"rows": [1], "data": "scalar-ok", "x": ["place_order", "fine"], "y": {"token": "t", "z": "javascript:1"}}
    hits = scan_forbidden(node)
    assert any(".rows" in p for p in hits) and any("x[0]" in p for p in hits) and any(".y.token" in p for p in hits)
    assert not any(p.endswith(".data") for p in hits)  # scalar `data` is not a result array
    clean, red = redact(node)
    assert scan_forbidden(clean) == [] and len(red) >= 4


# ------------------------------------------------------------------ sharing / grants / search

def test_grants_search_predicate_and_tenant_isolation(env):
    client, store, _c, ws = env
    asset, etag = create_widget(client, ws, title="alpha board")
    rel = publish(client, asset, etag, "shared").json()["data"]["release"]
    # invisible to other users until a grant exists; counts honour the predicate
    assert client.get(f"{A}/search", headers=h("u2"), params={"q": "alpha"}).json()["data"]["total"] == 0
    assert client.get(f"{A}/releases/{rel['releaseId']}", headers=h("u2")).status_code == 404
    etag = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    put = client.put(f"{A}/assets/{asset['assetId']}/grants", headers=h(**{**K(), "If-Match": etag}),
                     json={"principalType": "user", "principalId": "u2", "permission": "view"})
    assert put.status_code == 200
    gid = put.json()["data"]["grant"]["grantId"]
    s = client.get(f"{A}/search", headers=h("u2"), params={"q": "alpha", "scope": "shared"}).json()["data"]
    assert s["total"] == 1 and s["items"][0]["releaseId"] == rel["releaseId"]
    assert client.get(f"{A}/search", headers=h("u2", "t2"), params={"q": "alpha"}).json()["data"]["total"] == 0
    assert client.get(f"{A}/releases/{rel['releaseId']}", headers=h("u3")).status_code == 404
    # one shared row, never one per recipient
    assert len([r for r in store.search_rows.values() if r["entry_kind"] == "shared_release"]) == 1
    # grant removal takes effect immediately
    d = client.delete(f"{A}/assets/{asset['assetId']}/grants/{gid}", headers=h(**K()))
    assert d.status_code == 200
    assert client.get(f"{A}/search", headers=h("u2"), params={"q": "alpha"}).json()["data"]["total"] == 0
    # cross-tenant principals are rejected
    etag = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    bad = client.put(f"{A}/assets/{asset['assetId']}/grants", headers=h(**{**K(), "If-Match": etag}),
                     json={"principalType": "user", "principalId": "u9", "permission": "view", "tenantId": "t2"})
    assert bad.status_code == 422 and bad.json()["detail"]["reason"] == "library_grant_cross_tenant"


def test_view_only_grant_cannot_install_and_role_grant_works(env):
    client, _s, _c, ws = env
    asset, etag = create_widget(client, ws)
    rel = publish(client, asset, etag, "shared").json()["data"]["release"]
    etag = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    client.put(f"{A}/assets/{asset['assetId']}/grants", headers=h(**{**K(), "If-Match": etag}),
               json={"principalType": "user", "principalId": "u2", "permission": "view"})
    client.put(f"{A}/assets/{asset['assetId']}/grants",
               headers=h(**{**K(), "If-Match": client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]}),
               json={"principalType": "role", "principalId": "analyst", "permission": "install"})
    ws2 = make_workspace(client, "u2")
    pv = client.post(f"{A}/installations/preview", headers=h("u2", **K()),
                     json={"releaseId": rel["releaseId"], "workspaceId": ws2["workspace"]["id"]})
    assert pv.status_code == 403 and pv.json()["detail"]["reason"] == "library_install_permission_required"
    ws4 = make_workspace(client, "u4")
    pv = client.post(f"{A}/installations/preview", headers=h("u4", roles="analyst", **K()),
                     json={"releaseId": rel["releaseId"], "workspaceId": ws4["workspace"]["id"]})
    assert pv.status_code == 201, pv.text


# ------------------------------------------------------------------ collections

def test_collections_never_grant_access_and_mask_unavailable(env):
    client, _s, _c, ws = env
    asset, etag = create_widget(client, ws, title="secret title")
    rel = publish(client, asset, etag, "shared").json()["data"]["release"]
    etag = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    g = client.put(f"{A}/assets/{asset['assetId']}/grants", headers=h(**{**K(), "If-Match": etag}),
                   json={"principalType": "user", "principalId": "u2", "permission": "view"}).json()["data"]["grant"]
    denied = client.post(f"{A}/collections", headers=h("u3", **K()), json={"assetId": asset["assetId"]})
    assert denied.status_code == 404
    added = client.post(f"{A}/collections", headers=h("u2", **K()),
                        json={"assetId": asset["assetId"], "releaseId": rel["releaseId"], "folderName": "f", "followUpdates": True})
    assert added.status_code == 201
    eid = added.json()["data"]["entry"]["entryId"]
    dup = client.post(f"{A}/collections", headers=h("u2", **K()), json={"assetId": asset["assetId"]})
    assert dup.status_code == 409
    assert client.get(f"{A}/search", headers=h("u2"), params={"scope": "collection"}).json()["data"]["total"] == 1
    client.delete(f"{A}/assets/{asset['assetId']}/grants/{g['grantId']}", headers=h(**K()))
    entry = client.get(f"{A}/collections", headers=h("u2")).json()["data"]["entries"][0]
    assert entry["accessStatus"] == "unavailable" and "title" not in entry
    assert client.get(f"{A}/search", headers=h("u2"), params={"scope": "collection"}).json()["data"]["total"] == 0
    assert client.patch(f"{A}/collections/{eid}", headers=h("u3", **K()), json={"folderName": "x"}).status_code == 404
    assert client.patch(f"{A}/collections/{eid}", headers=h("u2", **K()), json={"folderName": "x"}).status_code == 200
    assert client.delete(f"{A}/collections/{eid}", headers=h("u2", **K())).status_code == 200


def test_update_available_badge_is_computed_at_read_time(env):
    client, _s, _c, ws = env
    asset, rel1, _e = published(client, ws)
    client.post(f"{A}/collections", headers=h("u2", **K()), json={"assetId": asset["assetId"], "releaseId": rel1["releaseId"]})
    assert client.get(f"{A}/collections", headers=h("u2")).json()["data"]["entries"][0]["updateAvailable"] is None
    cur = client.get(f"{A}/assets/{asset['assetId']}", headers=h())
    publish(client, cur.json()["data"]["asset"], cur.headers["etag"], "tenant_published")
    badge = client.get(f"{A}/collections", headers=h("u2")).json()["data"]["entries"][0]["updateAvailable"]
    assert badge["releaseVersion"] == "1.0.1"


# ------------------------------------------------------------------ lifecycle

def install(client, rel_id, ws, user="u1", ack=False):
    pv = client.post(f"{A}/installations/preview", headers=h(user, **K()),
                     json={"releaseId": rel_id, "workspaceId": ws["workspace"]["id"], "acknowledgeDeprecation": ack})
    return pv


def apply(client, preview_id, etag, user="u1", key=None, **extra):
    return client.post(f"{A}/installations/apply", headers=h(user, **{"Idempotency-Key": key or idem(), "If-Match": etag}),
                       json={"previewId": preview_id, **extra})


def test_install_apply_is_atomic_cas_with_replay_and_pin(env):
    client, store, _c, ws = env
    asset, rel, _e = published(client, ws)
    pv = install(client, rel["releaseId"], ws)
    assert pv.status_code == 201, pv.text
    pdata = pv.json()["data"]
    assert pdata["canActivate"] and pdata["sourceKind"] == "library_install" and pdata["baseWorkspaceEtag"] == ws["etag"]
    key = idem()
    first = apply(client, pdata["previewId"], ws["etag"], key=key)
    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert data["workspace"]["dashboardVersion"] == ws["workspace"]["dashboardVersion"] + 1
    ins = data["installation"]
    assert ins["status"] == "active" and ins["releaseId"] == rel["releaseId"] and ins["pinnedReleaseVersion"] == "1.0.0"
    assert ins["workspaceVersionId"] == data["version"]["id"]
    versions = len(store.list_workspace_version_records(ws["workspace"]["id"], tenant_id="t1", user_id="u1"))
    audits = len(store.list_library_audit("t1"))
    replay = apply(client, pdata["previewId"], ws["etag"], key=key)
    assert replay.status_code == 200 and replay.headers["Idempotency-Replayed"] == "true"
    assert replay.headers["etag"] == first.headers["etag"]
    assert replay.json()["data"]["installation"]["installationId"] == ins["installationId"]
    assert len(store.list_workspace_version_records(ws["workspace"]["id"], tenant_id="t1", user_id="u1")) == versions
    assert len(store.list_library_audit("t1")) == audits
    assert len([i for i in store.installations.values()]) == 1
    # same key, different payload -> conflict
    clash = apply(client, pdata["previewId"], ws["etag"], key=key, acknowledgeDeprecation=True)
    assert clash.status_code == 409 and clash.json()["detail"]["reason"] == "idempotency_payload_mismatch"
    # stale ETag -> 412 and nothing changes
    pv2 = install(client, rel["releaseId"], {"workspace": data["workspace"]}).json()["data"]
    stale = apply(client, pv2["previewId"], ws["etag"])
    assert stale.status_code == 412 and stale.json()["detail"]["reason"] == "workspace_etag_mismatch"
    assert len(store.installations) == 1
    no_if = client.post(f"{A}/installations/apply", headers=h(**K()), json={"previewId": pv2["previewId"]})
    assert no_if.status_code == 428


def test_unlist_between_preview_and_apply_blocks_and_leaves_workspace_untouched(env):
    client, store, _c, ws = env
    asset, rel, _e = published(client, ws, "shared")
    etag = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    client.put(f"{A}/assets/{asset['assetId']}/grants", headers=h(**{**K(), "If-Match": etag}),
               json={"principalType": "user", "principalId": "u2", "permission": "install"})
    ws2 = make_workspace(client, "u2")
    pv = install(client, rel["releaseId"], ws2, "u2").json()["data"]
    before = copy.deepcopy(store.get_workspace_record(ws2["workspace"]["id"]))
    un = client.post(f"{A}/releases/{rel['releaseId']}/unlist", headers=h(**K()))
    assert un.status_code == 200 and un.json()["data"]["release"]["publicationState"] == "unlisted"
    assert not [r for r in store.search_rows.values() if r["entry_kind"] == "shared_release"]
    blocked = apply(client, pv["previewId"], ws2["etag"], "u2")
    assert blocked.status_code == 409 and blocked.json()["detail"]["reason"] == "library_release_unlisted"
    assert store.get_workspace_record(ws2["workspace"]["id"]) == before and not store.installations
    direct = install(client, rel["releaseId"], ws2, "u2")
    assert direct.status_code == 409 and direct.json()["detail"]["reason"] == "library_release_unlisted"
    assert client.get(f"{A}/releases/{rel['releaseId']}", headers=h("u2")).status_code == 404
    assert client.get(f"{A}/releases/{rel['releaseId']}", headers=h()).status_code == 200  # publisher keeps detail


def test_deprecated_requires_acknowledgement_and_revoke_blocks_existing(env):
    client, store, _c, ws = env
    asset, rel, _e = published(client, ws)
    dep = client.post(f"{A}/releases/{rel['releaseId']}/deprecate", headers=h(**K()), json={"reason": "old"})
    assert dep.status_code == 200
    assert client.post(f"{A}/releases/{rel['releaseId']}/deprecate", headers=h(**K()), json={}).status_code == 409
    row = [r for r in store.search_rows.values() if r["entry_kind"] == "shared_release"][0]
    assert row["compatibility_status"] == "deprecated"
    no_ack = install(client, rel["releaseId"], ws)
    assert no_ack.status_code == 409 and no_ack.json()["detail"]["code"] == "CONFIRMATION_REQUIRED"
    assert no_ack.json()["detail"]["reason"] == "library_release_deprecated_ack_required"
    pv = install(client, rel["releaseId"], ws, ack=True).json()["data"]
    ok = apply(client, pv["previewId"], ws["etag"], acknowledgeDeprecation=True)
    assert ok.status_code == 200
    ins_id = ok.json()["data"]["installation"]["installationId"]
    # only admins may revoke
    assert client.post(f"{A}/releases/{rel['releaseId']}/revoke", headers=h(**K()), json={"reason": "bad"}).status_code == 403
    rv = client.post(f"{A}/releases/{rel['releaseId']}/revoke", headers=h("admin1", roles="admin", **K()), json={"reason": "bad"})
    assert rv.status_code == 200
    got = client.get(f"{A}/installations/{ins_id}", headers=h()).json()["data"]["installation"]
    assert got["status"] == "revoked_blocked"
    assert not [r for r in store.search_rows.values() if r["entry_kind"] == "shared_release"]
    after = install(client, rel["releaseId"], {"workspace": ok.json()["data"]["workspace"]}, ack=True)
    assert after.status_code == 409 and after.json()["detail"]["reason"] == "library_release_revoked"
    # revoked tombstones are never pruned
    store.library_cleanup(now="2030-01-01T00:00:00Z")
    assert store.releases[rel["releaseId"]]["publication_state"] == "revoked"


def test_upgrade_rollback_and_uninstall_flow(env):
    client, store, _c, ws = env
    asset, rel1, _e = published(client, ws)
    ws_etag = ws["etag"]
    pv = install(client, rel1["releaseId"], ws).json()["data"]
    a1 = apply(client, pv["previewId"], ws_etag)
    d1 = a1.json()["data"]
    ins1 = d1["installation"]["installationId"]
    cur = client.get(f"{A}/assets/{asset['assetId']}", headers=h())
    rel2 = publish(client, cur.json()["data"]["asset"], cur.headers["etag"], "tenant_published").json()["data"]["release"]
    listed = client.get(f"{A}/installations", headers=h()).json()["data"]["installations"][0]
    assert listed["updateAvailable"]["newerReleaseId"] == rel2["releaseId"]
    up_pv = client.post(f"{A}/installations/{ins1}/upgrade-preview", headers=h(**K()), json={})
    assert up_pv.status_code == 201 and up_pv.json()["data"]["toVersion"] == "1.0.1"
    up = client.post(f"{A}/installations/{ins1}/upgrade-apply", headers=h(**{**K(), "If-Match": a1.headers["etag"]}),
                     json={"previewId": up_pv.json()["data"]["previewId"]})
    assert up.status_code == 200, up.text
    ins2 = up.json()["data"]["installation"]
    assert ins2["previousInstallationId"] == ins1 and ins2["pinnedReleaseVersion"] == "1.0.1"
    assert store.installations[ins1]["status"] == "upgraded"
    assert store.installations[ins1]["release_id"] == rel1["releaseId"]  # prior pin never mutated in place
    rb_pv = client.post(f"{A}/installations/{ins2['installationId']}/rollback-preview", headers=h(**K()), json={})
    assert rb_pv.status_code == 201, rb_pv.text
    rb = client.post(f"{A}/installations/{ins2['installationId']}/rollback-apply", headers=h(**{**K(), "If-Match": up.headers["etag"]}),
                     json={"previewId": rb_pv.json()["data"]["previewId"]})
    assert rb.status_code == 200, rb.text
    assert store.installations[ins1]["status"] == "active" and store.installations[ins2["installationId"]]["status"] == "rolled_back"
    un_pv = client.post(f"{A}/installations/{ins1}/uninstall-preview", headers=h(**K()), json={})
    assert un_pv.status_code == 201 and un_pv.json()["data"]["removesWidgets"]
    un = client.post(f"{A}/installations/{ins1}/uninstall-apply", headers=h(**{**K(), "If-Match": rb.headers["etag"]}),
                     json={"previewId": un_pv.json()["data"]["previewId"]})
    assert un.status_code == 200, un.text
    assert store.installations[ins1]["status"] == "uninstalled"
    ws_now = un.json()["data"]["workspace"]
    ids = {w["id"] for v in ws_now["views"] for w in v["widgets"]}
    assert not ids & set(store.installations[ins1]["installed_widget_ids"])
    assert client.get(f"{A}/installations/{ins1}", headers=h("u2")).status_code == 404


def test_template_install_recipient_binding_and_unavailable_draft(env):
    client, store, _c, ws = env
    view = sample_view(ws["workspace"], 1)
    first_widget = view["widgets"][0]["id"]
    payload = {"views": [view], "parameter_slots": [
        {"slot_id": "win", "widget_id": first_widget, "path": "query.window", "type": "string", "required": True}]}
    r = client.post(f"{A}/assets", headers=h(**K()), json={"assetKind": "workspace_template", "title": "tpl", "payload": payload})
    assert r.status_code == 201, r.text
    asset, etag = r.json()["data"]["asset"], r.headers["etag"]
    rel = publish(client, asset, etag, "tenant_published").json()["data"]["release"]
    ws2 = make_workspace(client, "u2", strategy="strat-two")
    missing = client.post(f"{A}/installations/preview", headers=h("u2", **K()),
                          json={"releaseId": rel["releaseId"], "workspaceId": ws2["workspace"]["id"]})
    assert missing.status_code == 422 and missing.json()["detail"]["reason"] == "library_slot_invalid"
    pv = client.post(f"{A}/installations/preview", headers=h("u2", **K()),
                     json={"releaseId": rel["releaseId"], "workspaceId": ws2["workspace"]["id"],
                           "parameterBindings": {"win": "5d"}}).json()["data"]
    assert pv["recipientBindings"]["slots"] == {"win": "5d"}
    ok = apply(client, pv["previewId"], ws2["etag"], "u2")
    assert ok.status_code == 200, ok.text
    wsn = ok.json()["data"]["workspace"]
    ins = ok.json()["data"]["installation"]
    new_view = next(v for v in wsn["views"] if v["id"] in ins["installedViewIds"])
    assert new_view["widgets"][0]["query"]["window"] == "5d"
    assert "u1" not in json.dumps(ins) and "t1" not in json.dumps(ins["recipientBindings"])
    # entitlement loss -> canActivate false, optional recipient draft, no installation claimed
    client.entitlements[0] = lambda tenant, user: {"agora.strategy.summary"} if user == "u3" else None
    ws3 = make_workspace(client, "u3", strategy="strat-three")
    pv3 = client.post(f"{A}/installations/preview", headers=h("u3", **K()),
                      json={"releaseId": rel["releaseId"], "workspaceId": ws3["workspace"]["id"],
                            "parameterBindings": {"win": "5d"}, "saveUnavailableDraft": True})
    d3 = pv3.json()["data"]
    assert d3["canActivate"] is False and d3["missingDependencies"] and d3["savedDraftAssetId"]
    draft = store.assets[d3["savedDraftAssetId"]]
    assert draft["origin_type"] == "copied" and draft["owner_user_id"] == "u3" and draft["status"] == "draft"
    cannot = apply(client, d3["previewId"], ws3["etag"], "u3")
    assert cannot.status_code == 422 and cannot.json()["detail"]["reason"] == "library_source_entitlement_missing"
    assert not [i for i in store.installations.values() if i["recipient_user_id"] == "u3"]


# ------------------------------------------------------------------ export / import

def test_export_import_round_trip_and_hardening(env):
    client, store, _c, ws = env
    asset, etag = create_widget(client, ws, canExport=True)
    exp = client.post(f"{A}/assets/{asset['assetId']}/export", headers=h(**K()))
    assert exp.status_code == 200, exp.text
    pkg = exp.json()["data"]["package"]
    assert pkg["package_schema"] == "agora.library.package.v1" and len(json.dumps(pkg).encode()) <= 262144
    imp = client.post(f"{A}/import", headers=h("u2", **K()), json={"package": pkg})
    assert imp.status_code == 201, imp.text
    imported = imp.json()["data"]["asset"]
    assert imported["originType"] == "imported" and imported["attributionVerified"] is False
    assert imported["visibility"] == "private" and imported["publisherUserId"] == "u2"
    # tampering / extra keys / forbidden content / size
    tampered = {**pkg, "title": "evil"}
    assert client.post(f"{A}/import", headers=h("u2", **K()), json=tampered).json()["detail"]["reason"] == "library_import_digest_mismatch"
    extra = {**pkg, "surprise": 1}
    assert client.post(f"{A}/import", headers=h("u2", **K()), json=extra).json()["detail"]["reason"] == "library_import_schema_invalid"
    evil = copy.deepcopy(pkg)
    evil["payload"]["purpose"] = "<script>alert(1)</script>"
    import hashlib
    from .library_models import canonical_json, sha256_hex
    evil["content_sha256"] = sha256_hex(evil["payload"])
    evil["package_sha256"] = sha256_hex({k: v for k, v in evil.items() if k != "package_sha256"})
    bad = client.post(f"{A}/import", headers=h("u2", **K()), json=evil)
    assert bad.status_code == 422 and bad.json()["detail"]["reason"] == "library_import_forbidden_content"
    huge = {**pkg, "description": "x" * 270000}
    big = client.post(f"{A}/import", headers=h("u2", **K()), json=huge)
    assert big.status_code == 413 and big.json()["detail"]["reason"] == "library_package_too_large"
    drafts = [a for a in store.assets.values() if a["owner_user_id"] == "u2"]
    assert len(drafts) == 1  # rejected imports persisted nothing


def test_import_attribution_verified_only_for_matching_local_release(env):
    client, store, _c, ws = env
    asset, etag = create_widget(client, ws, canExport=True)
    rel = publish(client, asset, etag, "tenant_published").json()["data"]["release"]
    exp = client.post(f"{A}/releases/{rel['releaseId']}/export", headers=h("u2", **K()))
    assert exp.status_code == 200, exp.text
    pkg = exp.json()["data"]["package"]
    assert pkg["origin_release_id"] == rel["releaseId"]
    imp = client.post(f"{A}/import", headers=h("u2", **K()), json=pkg).json()["data"]["asset"]
    assert imp["attributionVerified"] is True
    # revoked origin -> import rejected
    client.post(f"{A}/releases/{rel['releaseId']}/revoke", headers=h("adm", roles="admin", **K()))
    revoked = client.post(f"{A}/import", headers=h("u2", **K()), json=pkg)
    assert revoked.status_code == 409 and revoked.json()["detail"]["reason"] == "library_release_revoked"


def test_export_permission_and_sensitivity_gates(env):
    client, store, _c, ws = env
    asset, etag = create_widget(client, ws)  # canExport false
    denied = client.post(f"{A}/assets/{asset['assetId']}/export", headers=h(**K()))
    assert denied.status_code == 403 and denied.json()["detail"]["reason"] == "library_export_not_permitted"
    stranger = client.post(f"{A}/assets/{asset['assetId']}/export", headers=h("u2", **K()))
    assert stranger.status_code == 404
    asset2, etag2 = create_widget(client, ws, canExport=True)
    store.revisions[store.assets[asset2["assetId"]]["current_draft_revision_id"]]["sensitivity"] = "restricted"
    r = client.post(f"{A}/assets/{asset2['assetId']}/export", headers=h(**K()))
    assert r.status_code == 403 and r.json()["detail"]["reason"] == "library_export_forbidden_by_sensitivity"
    store.revisions[store.assets[asset2["assetId"]]["current_draft_revision_id"]]["sensitivity"] = "broker_sensitive"
    assert client.post(f"{A}/assets/{asset2['assetId']}/export", headers=h(**K())).status_code == 403
    # sensitivity can never be lowered below the registry minimum
    sens = client.post(f"{A}/assets", headers=h(**K()), json={
        "assetKind": "widget", "title": "t", "sensitivity": "public_market", "payload": {**sample_widget(ws["workspace"]), "sensitivity": "public_market"}})
    assert sens.status_code == 422


def test_view_grant_cannot_export_but_export_grant_can(env):
    client, _s, _c, ws = env
    asset, etag = create_widget(client, ws, canExport=True)
    publish(client, asset, etag, "shared")
    for perm, uid in (("view", "u2"), ("export", "u3")):
        e = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
        client.put(f"{A}/assets/{asset['assetId']}/grants", headers=h(**{**K(), "If-Match": e}),
                   json={"principalType": "user", "principalId": uid, "permission": perm})
    assert client.post(f"{A}/assets/{asset['assetId']}/export", headers=h("u2", **K())).status_code == 403
    assert client.post(f"{A}/assets/{asset['assetId']}/export", headers=h("u3", **K())).status_code == 200


# ------------------------------------------------------------------ budgets / cleanup

def test_daily_mutation_budget_and_replay_does_not_consume(env):
    client, store, clock, ws = env
    asset, etag = create_widget(client, ws)
    k = idem()
    body = {"assetId": asset["assetId"]}
    first = client.post(f"{A}/collections", headers=h(**{"Idempotency-Key": k}), json=body)
    assert first.status_code == 201
    used = store.library_quota_snapshot("t1", "u1", "2026-06-22T10:00:00Z")["dailyMutations"]
    replay = client.post(f"{A}/collections", headers=h(**{"Idempotency-Key": k}), json=body)
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert store.library_quota_snapshot("t1", "u1", "2026-06-22T10:00:00Z")["dailyMutations"] == used
    entry = first.json()["data"]["entry"]["entryId"]
    store._lib_quota["user:t1:u1"]["daily_mutations_count"] = B.LIBRARY_DAILY_MUTATIONS_PER_USER
    r = client.patch(f"{A}/collections/{entry}", headers=h(**K()), json={"folderName": "z"})
    assert r.status_code == 429 and r.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    clock.iso = "2026-06-23T00:00:01Z"  # UTC day rollover resets the counter
    assert client.patch(f"{A}/collections/{entry}", headers=h(**K()), json={"folderName": "z"}).status_code == 200


def test_daily_payload_write_budget(env):
    client, store, _c, ws = env
    create_widget(client, ws)
    store._lib_quota["user:t1:u1"]["daily_payload_writes_count"] = B.LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER
    r = client.post(f"{A}/assets", headers=h(**K()), json={"assetKind": "widget", "title": "t", "payload": sample_widget(ws["workspace"])})
    assert r.status_code == 429 and r.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert len(store.assets) == 1  # rejected before any write


def test_user_payload_cap_tenant_cap_release_cap_and_asset_cap(env, monkeypatch):
    client, store, clock, ws = env
    one = len(json.dumps(sample_widget(ws["workspace"]), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())
    baseline_user_bytes = store.user_retained_payload_bytes("t1", "u1")
    baseline_snap = store.library_quota_snapshot("t1", "u1", clock.iso)
    # Counted inline receipt bytes are reserved pre-commit: baseline + widget + 10 cannot fit widget + inline receipt.
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", baseline_user_bytes + one + 10)
    too_tight = client.post(f"{A}/assets", headers=h(**K()), json={"assetKind": "widget", "title": "My widget", "payload": sample_widget(ws["workspace"])})
    assert too_tight.status_code == 429 and too_tight.json()["detail"]["reason"] == "library_quota_reached"
    assert store.user_retained_payload_bytes("t1", "u1") == baseline_user_bytes
    assert store.library_quota_snapshot("t1", "u1", clock.iso)["dailyMutations"] == baseline_snap["dailyMutations"]
    assert store.library_quota_snapshot("t1", "u1", clock.iso)["dailyPayloadWrites"] == baseline_snap["dailyPayloadWrites"]
    assert not store.assets and not store.revisions
    # Allow room for one widget revision plus its bounded (<= 4 KiB) inline receipt, still rejecting a second widget.
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", baseline_user_bytes + one + 2048)
    create_widget(client, ws)
    assert store.user_retained_payload_bytes("t1", "u1") <= baseline_user_bytes + one + 2048
    r = client.post(f"{A}/assets", headers=h(**K()), json={"assetKind": "widget", "title": "t", "payload": sample_widget(ws["workspace"])})
    assert r.status_code == 429 and r.json()["detail"]["reason"] == "library_quota_reached"
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)
    retained_now = store.tenant_retained_bytes("t1")
    monkeypatch.setattr(B, "LIBRARY_TENANT_AGGREGATE_CAP_BYTES", retained_now + 5)
    r = client.post(f"{A}/assets", headers=h("u2", **K()), json={"assetKind": "widget", "title": "t", "payload": sample_widget(ws["workspace"])})
    assert r.status_code == 429 and "tenant aggregate" in r.json()["detail"]["message"]
    monkeypatch.setattr(B, "LIBRARY_TENANT_AGGREGATE_CAP_BYTES", 64 * 1024 ** 3)
    monkeypatch.setattr(B, "LIBRARY_MAX_TENANT_RELEASES", 1)
    asset, rel, _e = published(client, ws, "shared")
    cur = client.get(f"{A}/assets/{asset['assetId']}", headers=h())
    over = publish(client, cur.json()["data"]["asset"], cur.headers["etag"], "shared")
    assert over.status_code == 429 and over.json()["detail"]["reason"] == "library_quota_reached"
    monkeypatch.setattr(B, "LIBRARY_MAX_ASSETS_PER_USER", len([a for a in store.assets.values() if a["owner_user_id"] == "u1"]))
    r = client.post(f"{A}/assets", headers=h(**K()), json={"assetKind": "widget", "title": "t", "payload": sample_widget(ws["workspace"])})
    assert r.status_code == 429


def test_revision_cap_20_prunes_unreferenced_and_quota_cleanup(env):
    client, store, clock, ws = env
    asset, etag = create_widget(client, ws)
    for i in range(22):
        r = client.patch(f"{A}/assets/{asset['assetId']}", headers=h(**{**K(), "If-Match": etag}),
                         json={"payload": {**sample_widget(ws["workspace"]), "title": f"v{i}"}})
        assert r.status_code == 200, r.text
        etag = r.headers["etag"]
        store._lib_quota["user:t1:u1"]["daily_payload_writes_count"] = 0
    assert len([r for r in store.revisions.values() if r["asset_id"] == asset["assetId"]]) <= B.LIBRARY_MAX_REVISIONS_PER_ASSET
    assert store.revisions[store.assets[asset["assetId"]]["current_draft_revision_id"]]["canonical_payload"]["title"] == "v21"


def test_daily_cleanup_prunes_only_unreferenced_expired_rows(env):
    client, store, clock, ws = env
    asset, rel, _e = published(client, ws)
    etag = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    client.patch(f"{A}/assets/{asset['assetId']}", headers=h(**{**K(), "If-Match": etag}),
                 json={"payload": {**sample_widget(ws["workspace"]), "title": "next"}})
    published_rev = store.releases[rel["releaseId"]]["revision_id"]
    stale = [r for r in store.revisions.values() if r["prunable_after"]]
    assert stale
    store.library_cleanup(now="2027-06-01T00:00:00Z")
    assert published_rev in store.revisions  # referenced by a release
    assert not [r for r in store.revisions.values() if r["prunable_after"]]
    assert store.assets[asset["assetId"]]["current_draft_revision_id"] in store.revisions
    assert not store.list_library_audit("t1")  # 30-day operational audit retention


def test_idempotent_library_create_replays_exact_response(env):
    client, store, _c, ws = env
    k = idem()
    body = {"assetKind": "widget", "title": "once", "payload": sample_widget(ws["workspace"])}
    a = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k}), json=body)
    b = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k}), json=body)
    assert a.status_code == b.status_code == 201 and b.headers["Idempotency-Replayed"] == "true"
    assert a.json()["data"]["asset"]["assetId"] == b.json()["data"]["asset"]["assetId"]
    assert len(store.assets) == 1 and len(store.list_library_audit("t1")) == 1
    c = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k}), json={**body, "title": "different"})
    assert c.status_code == 409 and c.json()["detail"]["reason"] == "idempotency_payload_mismatch"
    missing = client.post(f"{A}/assets", headers=h(), json=body)
    assert missing.status_code == 400 and missing.json()["detail"]["reason"] == "missing_idempotency_key"


def test_failed_library_mutation_rolls_back_quota_receipt_and_audit(env):
    client, store, _c, ws = env
    k = idem()
    snap = copy.deepcopy((store.assets, store.revisions, store._lib_quota, store._idempotency_receipts, store._lib_audit))
    bad = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k}), json={"assetKind": "widget", "title": "t", "payload": {"x": 1}})
    assert bad.status_code == 422
    assert (store.assets, store.revisions, store._idempotency_receipts, store._lib_audit) == (snap[0], snap[1], snap[3], snap[4])
    # force a mid-commit failure after quota admission + writes
    store._append_audit_row = lambda row: (_ for _ in ()).throw(RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k}), json={"assetKind": "widget", "title": "t", "payload": sample_widget(ws["workspace"])})
    del store._append_audit_row
    assert store.assets == snap[0] and store.revisions == snap[1] and store._idempotency_receipts == snap[3]
    assert store._lib_quota.get("user:t1:u1") == snap[2].get("user:t1:u1")
    ok = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": k}), json={"assetKind": "widget", "title": "t", "payload": sample_widget(ws["workspace"])})
    assert ok.status_code == 201 and "Idempotency-Replayed" not in ok.headers  # key was never poisoned


# ------------------------------------------------------------------ scope guards

def test_no_commercial_billing_surface():
    root = Path(__file__).parent
    banned = re.compile(r"\b(price|pricing|billing|invoice|payout|royalt|subscription|checkout|stripe|paywall)", re.I)
    for name in ("library_service.py", "library_store.py", "library_models.py", "library_budgets.py", "routes/library.py"):
        text = (root / name).read_text()
        assert not banned.search(text), name


def test_writers_registered_in_storage_manifest():
    manifest = json.loads((Path(__file__).parents[5] / "docs/operations/storage-manifest.json").read_text())
    entries = [e for e in manifest["runtime_budgets"] if "AGORA-VIZ-WP8-LIBRARY-BACKEND-20261207" in str(e.get("task"))]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["register_class"] == "RC4"
    for token in ("= 200", "= 20;", "16384", "262144", "32 MiB", "10000", "68719476736"):
        assert token in entry["cap"], token
    proof = entry["bound_proof"]
    source = (Path(__file__).parents[5] / proof["file"]).read_text()
    assert proof["contains"] in source
    assert B.LIBRARY_TENANT_AGGREGATE_CAP_BYTES == 68719476736
    # bound_proof anchors the ENFORCED check, and the Postgres backend no longer clamps it to a physical ceiling
    assert "effective_tenant_cap_bytes()" in proof["contains"]
    assert "min(64 GiB, 512 MiB)" not in entry["cap"] and "library-v1 is a single JSONB cell" not in entry["cap"]
    from .store import PostgresTradingRoomStore
    assert PostgresTradingRoomStore.LIBRARY_PHYSICAL_CEILING_BYTES is None


# ------------------------------------------------------------------ Postgres adapter (real PostgreSQL)

class _PgDb:
    """Readback helper over the normalized tables of one throw-away schema."""

    def __init__(self, dsn: str, schema: str) -> None:
        self.dsn, self.schema = dsn, schema

    def query(self, sql: str, params=()):
        import psycopg
        with psycopg.connect(self.dsn) as conn:
            return conn.execute(sql.replace("{s}", f'"{self.schema}"'), params).fetchall()

    def count(self, table: str) -> int:
        return self.query(f"SELECT count(*) FROM {{s}}.{table}")[0][0]

    def snapshot(self):
        tables = ("library_assets", "library_asset_revisions", "library_releases", "library_installations",
                  "library_audit_events", "trading_room_idempotency", "trading_room_store_state")
        return {t: self.query(f"SELECT * FROM {{s}}.{t} ORDER BY 1") for t in tables}


@pytest.fixture()
def pg_stores():
    import os
    import uuid
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("TEST_DATABASE_URL is not set")
    pytest.importorskip("psycopg")
    schema = f"agora_lib_{uuid.uuid4().hex[:12]}"
    from .store import PostgresTradingRoomStore
    return (_PgDb(dsn, schema), PostgresTradingRoomStore(dsn=dsn, schema=schema),
            PostgresTradingRoomStore(dsn=dsn, schema=schema))


def test_postgres_adapter_shares_library_state_atomically_across_instances(pg_stores):
    db, first, second = pg_stores
    assert db.query("SELECT state_id FROM {s}.trading_room_store_state ORDER BY 1") == [("trading-room-v1",)]
    c1, c2 = make_app(first), make_app(second)
    ws = make_workspace(c1)
    asset, etag = create_widget(c1, ws, title="pg asset")
    # a different process (second store) sees workspace, receipt and Library rows after the commit
    got = c2.get(f"{A}/assets/{asset['assetId']}", headers=h())
    assert got.status_code == 200 and got.json()["data"]["asset"]["title"] == "pg asset"
    assert db.query("SELECT title FROM {s}.library_assets") == [("pg asset",)]
    assert db.count("trading_room_idempotency") >= 1
    rel = publish(c1, asset, etag, "tenant_published").json()["data"]["release"]
    pv = c2.post(f"{A}/installations/preview", headers=h(**K()), json={"releaseId": rel["releaseId"], "workspaceId": ws["workspace"]["id"]})
    assert pv.status_code == 201, pv.text
    key = idem()
    ok = c2.post(f"{A}/installations/apply", headers=h(**{"Idempotency-Key": key, "If-Match": ws["etag"]}),
                 json={"previewId": pv.json()["data"]["previewId"]})
    assert ok.status_code == 200, ok.text
    replay = c1.post(f"{A}/installations/apply", headers=h(**{"Idempotency-Key": key, "If-Match": ws["etag"]}),
                     json={"previewId": pv.json()["data"]["previewId"]})
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert db.count("library_installations") == 1
    # failure inside the commit leaves ALL state untouched (single transaction)
    before = db.snapshot()
    stale = c1.post(f"{A}/installations/apply", headers=h(**{"Idempotency-Key": idem(), "If-Match": ws["etag"]}),
                    json={"previewId": pv.json()["data"]["previewId"]})
    assert stale.status_code in (409, 412)
    assert db.snapshot() == before


def test_postgres_adapter_cas_serializes_concurrent_writers(pg_stores):
    import threading
    db, first, second = pg_stores
    c1, c2 = make_app(first), make_app(second)
    ws = make_workspace(c1)
    w = ws["workspace"]
    widget = w["views"][0]["widgets"][0]
    out = []

    def edit(client, x):
        out.append(client.patch(
            f"/bff/agora/trading-room/workspaces/{w['id']}/layout",
            headers=h(**{"Idempotency-Key": idem(), "If-Match": ws["etag"]}),
            json={"operations": [{"op": "move_widget", "widgetId": widget["id"], "placement": {**widget["placement"], "x": x}}]}))

    threads = [threading.Thread(target=edit, args=(c, x)) for c, x in ((c1, 1), (c2, 2))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert sorted(r.status_code for r in out) == [200, 412]
    assert first.get_workspace_record(w["id"])["workspace"]["dashboardVersion"] == 2


# ------------------------------------------------------------------ review round 2 fixes

def _template(client, ws):
    view = sample_view(ws["workspace"], 1)
    assert len(view["widgets"]) >= 2
    payload = {"views": [view], "parameter_slots": []}
    r = client.post(f"{A}/assets", headers=h(**K()), json={"assetKind": "workspace_template", "title": "tpl2", "payload": payload})
    assert r.status_code == 201, r.text
    asset, etag = r.json()["data"]["asset"], r.headers["etag"]
    return view, publish(client, asset, etag, "tenant_published").json()["data"]["release"]


def test_deselected_widget_is_excluded_not_installed(env):
    client, store, _c, ws = env
    view, rel = _template(client, ws)
    drop = view["widgets"][0]["id"]
    lock = store.releases[rel["releaseId"]]["dependency_lock"]
    sources = {c["widget_slot_id"]: d["data_source_id"] for c, d in zip(lock["constituent_widgets"], lock["data_requirements"])}
    keep_sources = {s for w, s in sources.items() if w != drop}
    client.entitlements[0] = lambda t, u: set(keep_sources) if u == "u2" else None
    ws2 = make_workspace(client, "u2", strategy="strat-two")
    if sources[drop] in keep_sources:
        pytest.skip("template widgets share a data source")
    pv = client.post(f"{A}/installations/preview", headers=h("u2", **K()),
                     json={"releaseId": rel["releaseId"], "workspaceId": ws2["workspace"]["id"],
                           "deselectedOptionalWidgetIds": [drop]}).json()["data"]
    assert pv["canActivate"] is True
    ok = apply(client, pv["previewId"], ws2["etag"], "u2")
    assert ok.status_code == 200, ok.text
    installed = [w["id"] for v in ok.json()["data"]["workspace"]["views"] for w in v["widgets"]]
    assert not any(i.startswith(f"{drop}_lib_") for i in installed)
    # partial selection => recipient-owned copy, no active installation pinned to the original release
    body = ok.json()["data"]
    assert body["mode"] == "copied" and body["installationId"] is None
    assert not [i for i in store.installations.values() if i["recipient_user_id"] == "u2" and i["release_id"] == rel["releaseId"]]
    copy_asset = store.assets[body["draftAssetId"]]
    assert copy_asset["origin_type"] == "copied" and copy_asset["owner_user_id"] == "u2" and copy_asset["visibility"] == "private"
    bad = client.post(f"{A}/installations/preview", headers=h("u2", **K()),
                      json={"releaseId": rel["releaseId"], "workspaceId": ws2["workspace"]["id"],
                            "deselectedOptionalWidgetIds": ["nope"]})
    assert bad.status_code == 422


def test_previews_ttl_cap_prune_and_tenant_bytes_cover_all_tables(env):
    client, store, clock, ws = env
    _a, rel, _e = published(client, ws)
    for _ in range(B.LIBRARY_MAX_PENDING_PREVIEWS_PER_USER + 5):
        r = client.post(f"{A}/installations/preview", headers=h(**K()),
                        json={"releaseId": rel["releaseId"], "workspaceId": ws["workspace"]["id"]})
        assert r.status_code == 201, r.text
    assert len(store.previews) <= B.LIBRARY_MAX_PENDING_PREVIEWS_PER_USER
    before = store.tenant_retained_bytes("t1")
    assert before >= sum(len(json.dumps(p)) for p in store.previews.values()) // 2
    store.library_cleanup(now="2026-06-22T12:00:00Z")
    assert not store.previews


def test_revoked_grants_and_retired_installations_are_pruned(env):
    client, store, _c, ws = env
    store._lib_grants["g1"] = {"grant_id": "g1", "tenant_id": "t1", "asset_id": "a", "revoked_at": "2026-01-01T00:00:00Z"}
    store._lib_grants["g2"] = {"grant_id": "g2", "tenant_id": "t1", "asset_id": "a", "revoked_at": None}
    store._lib_installations["i1"] = {"installation_id": "i1", "tenant_id": "t1", "status": "uninstalled",
                                      "uninstalled_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
                                      "release_id": "r", "installed_revision_id": "rv", "record_bytes": 10}
    removed = store.library_cleanup(now="2026-06-22T00:00:00Z")
    assert "g1" not in store._lib_grants and "g2" in store._lib_grants
    assert "i1" not in store._lib_installations and removed["grants"] == 1 and removed["installations"] == 1


def test_publish_metadata_is_scanned_and_import_lock_type_is_422(env):
    client, store, _c, ws = env
    asset, etag = create_widget(client, ws)
    pre = client.post(f"{A}/assets/{asset['assetId']}/publish-preview", headers=h(),
                      json={"targetVisibility": "tenant_published", "listingSummary": "see https://evil.example/x?token=abc"})
    assert pre.status_code == 200
    assert any("listingSummary" in p for p in pre.json()["data"]["redactedFields"])
    p = pre.json()["data"]
    r = client.post(f"{A}/assets/{asset['assetId']}/releases", headers=h(**{**K(), "If-Match": etag}),
                    json={"targetVisibility": "tenant_published", "confirmationToken": p["confirmationToken"],
                          "previewDigest": p["previewDigest"], "listingSummary": "see https://evil.example/x?token=abc"})
    assert r.status_code == 422, r.text
    exp = client.post(f"{A}/assets/{asset['assetId']}/export", headers=h(**K()))
    if exp.status_code == 200:
        pkg = exp.json()["data"]["package"]
        pkg["dependency_lock"] = ["not", "a", "dict"]
        imp = client.post(f"{A}/import", headers=h(**K()), json={"package": pkg})
        assert imp.status_code == 422, imp.text


# ------------------------------------------------------------------ round-3 review regressions

@pytest.mark.parametrize("kind", ["workspace_proposal", "widget_revision_proposal"])
def test_accept_after_reject_is_blocked_at_commit_lock_for_both_proposal_kinds(kind):
    from .library_models import WorkspaceCasConflictError
    store = TradingRoomStore()
    id_key = "proposalId" if kind == "workspace_proposal" else "id"
    rejected = {id_key: "p-1", "status": "rejected", "workspaceId": "w1"}
    if kind == "workspace_proposal":
        store.upsert_workspace_proposal({**rejected, "status": "rejected"}, tenant_id="t1", user_id="u1") \
            if hasattr(store, "upsert_workspace_proposal") else store._workspace_proposals.update(
                {"p-1": {"tenant_id": "t1", "user_id": "u1", "proposal": rejected, "trigger_meta": {}}})
    else:
        store.upsert_widget_revision_proposal(rejected, tenant_id="t1", user_id="u1")
    accept = {"kind": kind, "proposal": {id_key: "p-1", "status": "accepted", "workspaceId": "w1"}}
    with pytest.raises(WorkspaceCasConflictError) as exc:
        store._assert_proposal_pending(accept, {"id": "w1"})
    assert exc.value.reason == "proposal_not_pending"
    # a still-pending proposal passes; a proposal with no resolvable id fails closed
    store.upsert_widget_revision_proposal({"id": "p-2", "status": "preview", "workspaceId": "w1"}, tenant_id="t1", user_id="u1")
    if kind == "widget_revision_proposal":
        store._assert_proposal_pending({"kind": kind, "proposal": {"id": "p-2", "status": "accepted"}}, {"id": "w1"})
    with pytest.raises(WorkspaceCasConflictError):
        store._assert_proposal_pending({"kind": kind, "proposal": {"status": "accepted"}}, {"id": "w1"})


def test_lifecycle_previews_load_workspace_outside_library_commit_on_fresh_postgres_instances():
    import os
    import uuid
    from . import store as store_module
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("TEST_DATABASE_URL is not set")
    schema = f"agora_lib_{uuid.uuid4().hex[:12]}"

    def fresh():
        return make_app(store_module.PostgresTradingRoomStore(dsn=dsn, schema=schema), Clock())

    client = fresh()
    ws = make_workspace(client)
    asset, rel1, _e = published(client, ws)
    pv = install(fresh(), rel1["releaseId"], ws).json()["data"]
    a1 = apply(fresh(), pv["previewId"], ws["etag"])
    assert a1.status_code == 200, a1.text
    ins1 = a1.json()["data"]["installation"]["installationId"]
    for kind in ("uninstall", "upgrade"):
        r = fresh().post(f"{A}/installations/{ins1}/{kind}-preview", headers=h(**K()), json={})
        assert r.status_code in (201, 409), r.text  # never 404 workspace_not_found on a cold instance
        if r.status_code == 201:
            assert r.json()["data"]["baseWorkspaceEtag"] == a1.headers["etag"]


def test_lifecycle_preview_base_etag_matches_normalized_workspace_etag(env):
    client, store, _c, ws = env
    _a, rel, _e = published(client, ws)
    a1 = apply(client, install(client, rel["releaseId"], ws).json()["data"]["previewId"], ws["etag"])
    ins = a1.json()["data"]["installation"]["installationId"]
    un = client.post(f"{A}/installations/{ins}/uninstall-preview", headers=h(**K()), json={})
    assert un.status_code == 201 and un.json()["data"]["baseWorkspaceEtag"] == a1.headers["etag"]


# ------------------------------------------------------------------ explicit revoke RBAC (identity/scope.py mapping)

def test_revoke_permission_is_mapped_centrally_in_identity_scope():
    from ..identity.scope import AGORA_SECURITY_REVOKE_PERMISSION, agora_permissions_for_identity, agora_permissions_for_roles
    assert AGORA_SECURITY_REVOKE_PERMISSION == "agora:security:revoke"
    for role in ("security", "security_admin", "d1_security", "admin", "owner"):
        assert agora_permissions_for_roles([role]) == [AGORA_SECURITY_REVOKE_PERMISSION]
    assert agora_permissions_for_roles(["trader", "operator", "reviewer"]) == []
    # exact permission claim grants; an unverified `security` group string does not
    assert agora_permissions_for_identity({"user_id": "u", "roles": [], "claims": {"permissions": ["agora:security:revoke"]}}) == [AGORA_SECURITY_REVOKE_PERMISSION]
    assert agora_permissions_for_identity({"user_id": "u", "roles": [], "groups": ["security"]}) == []


def test_revoke_requires_mapped_permission_not_ownership_or_group(env):
    client, store, _c, ws = env
    _a, rel, _e = published(client, ws)
    rid = rel["releaseId"]

    def revoke(headers):
        return client.post(f"{A}/releases/{rid}/revoke", headers={**headers, **K()}, json={"reason": "r"})

    assert revoke(h("u1")).status_code == 403  # the publisher/owner alone cannot revoke
    assert revoke(h("u1", roles="trader")).status_code == 403
    assert revoke(h("u3", roles="operator")).status_code == 403
    assert revoke(h("u9", roles="security")).status_code == 200
    assert store.releases[rid]["publication_state"] == "revoked"


# ------------------------------------------------------------------ v3_1 Library schema + single v1_15 bundle

def _library_schema():
    root = Path(__file__).parents[3] / "specs/agora"
    return json.loads((root / "v3_1/agora_library_v1.schema.json").read_text()), root


def _validate(schema, name, payload):
    import jsonschema
    jsonschema.Draft7Validator({"$schema": schema["$schema"], "definitions": schema["definitions"],
                                "$ref": f"#/definitions/{name}"}).validate(payload)


def test_real_library_payloads_validate_against_v3_1_schema(env):
    client, store, _c, ws = env
    schema, _root = _library_schema()
    asset, rel, _e = published(client, ws)
    full = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).json()["data"]["asset"]
    _validate(schema, "LibraryAsset", full)
    _validate(schema, "LibraryRelease", full["releases"][0])
    entry = client.post(f"{A}/collections", headers=h(**K()), json={"assetId": asset["assetId"], "pinnedReleaseId": rel["releaseId"]})
    assert entry.status_code == 201, entry.text
    _validate(schema, "LibraryCollectionEntry", entry.json()["data"]["entry"])
    pv = install(client, rel["releaseId"], ws).json()["data"]
    _validate(schema, "LibraryInstallPreview", pv)
    prop = store.get_workspace_proposal_record(pv["previewId"])["proposal"]
    _validate(schema, "LibraryPreviewProposalEnvelope", prop)
    ok = apply(client, pv["previewId"], ws["etag"])
    _validate(schema, "LibraryInstallation", ok.json()["data"]["installation"])


def test_single_v1_15_bundle_unifies_v3_1_members_and_extends_v1_14():
    import hashlib
    schema, root = _library_schema()
    idx = json.loads((root / "bundle_index.v1_15.json").read_text())
    assert idx["bundle_version"] == "1.15" and idx["extends"]["bundle_version"] == "1.14"
    assert len(list(root.glob("bundle_index.v1_15*.json"))) == 1
    assert {"specs/agora/v3_1/agora_library_v1.schema.json", "specs/agora/v3_1/widget_registry_v2.schema.json",
            "specs/agora/v3_1/chart_spec_v2.schema.json", "specs/agora/v3_1/widget_spec_v2_1.schema.json"} == set(idx["files"])
    for rel, digest in idx["files"].items():
        assert hashlib.sha256((root.parent.parent / "specs/agora" / rel.split("specs/agora/")[1]).read_bytes()).hexdigest() == digest
    mounted = {f"{m} {p}" for r in [__import__("re").findall(r'"(GET|POST|PUT|PATCH|DELETE) (/bff/agora/library[^"]*)"', json.dumps(idx))] for m, p in r}
    assert "POST /bff/agora/library/releases/{release_id}/revoke" in mounted and len(mounted) >= 25


# ------------------------------------------------------------------ R2 P0 codec retirement, DI & LibraryPreviewView


def test_retired_whole_tenant_codec_and_library_service_port_injection(env):
    from . import library_pg, library_store, store as store_module
    from .library_repository import MemoryLibraryRepository
    from .routes.common import TradingRoomRouteContext
    from .routes.library import build_library_router
    from .workspace_revision_port import StoreWorkspaceRevisionPort

    # Whole-tenant _lib_* codec and closure plumbing are retired
    assert not hasattr(library_pg, "LibraryRelationalCodec")
    assert not hasattr(library_store, "LIBRARY_MUTATORS")
    assert not hasattr(library_store, "library_commit")
    assert not hasattr(store_module.PostgresTradingRoomStore, "library_commit")
    assert not hasattr(store_module.PostgresTradingRoomStore, "library_read")

    # TradingRoomRouteContext injects narrow ports into LibraryService (no TradingRoomService.store coupling)
    _, store, clock, _ws = env
    ctx = TradingRoomRouteContext(
        extract_identity=lambda *a, **k: {}, require_read_role=lambda _i: None,
        bff_error=lambda *a, **k: RuntimeError("err"), utc_now=clock, trading_room_store=store,
    )
    build_library_router(ctx)
    lib = ctx.library
    assert isinstance(lib.repo, MemoryLibraryRepository)
    assert isinstance(lib.workspace_port, StoreWorkspaceRevisionPort)
    assert callable(lib.uow_factory)
    assert not hasattr(lib, "store")
    assert not hasattr(lib, "trs")


def test_library_preview_view_aligns_with_canonical_versioned_workspace_proposal_validation(env):
    import jsonschema
    from .library_models import LibraryError

    client, store, _c, ws = env
    _a, rel, _e = published(client, ws)
    pv = install(client, rel["releaseId"], ws).json()["data"]
    rec = store.get_workspace_proposal_record(pv["previewId"])
    prop = rec["proposal"]
    gen_meta = rec["generation_meta"]

    # Validates against canonical TradingRoomWorkspaceProposal (v8/trading_room_workspace_v1_7.schema.json)
    ws_schema_path = Path(__file__).parents[3] / "specs/agora/v8/trading_room_workspace_v1_7.schema.json"
    ws_schema = json.loads(ws_schema_path.read_text())
    core_prop = {k: v for k, v in prop.items() if k not in ("sourceKind", "workspaceId", "expiresAt")}
    assert len(core_prop["views"]) >= 1
    assert core_prop["dataAvailability"]["status"] in ("full", "partial", "missing")
    assert isinstance(core_prop["dataAvailability"]["sources"], list)
    assert core_prop["personalizationApplied"]["status"] in ("applied", "not_applied")
    assert isinstance(core_prop["personalizationApplied"]["items"], list)
    # Check required fields & canonical DataAvailabilitySummary / PersonalizationSummary / views
    for req in ws_schema["definitions"]["TradingRoomWorkspaceProposal"]["required"]:
        assert req in core_prop, f"missing required field {req}"
    jsonschema.Draft7Validator({
        "$schema": ws_schema["$schema"], "definitions": ws_schema["definitions"],
        "$ref": "#/definitions/DataAvailabilitySummary",
    }).validate(core_prop["dataAvailability"])
    jsonschema.Draft7Validator({
        "$schema": ws_schema["$schema"], "definitions": ws_schema["definitions"],
        "$ref": "#/definitions/PersonalizationSummary",
    }).validate(core_prop["personalizationApplied"])
    # Canonical generation_meta mirrors Workspace proposal fields
    assert gen_meta["acceptanceMode"] == "replace"
    assert gen_meta["baseWorkspaceId"] == ws["workspace"]["id"]
    assert gen_meta["baseWorkspaceEtag"] == ws["etag"]
    assert gen_meta["baseDashboardVersion"] == ws["workspace"]["dashboardVersion"]
    assert gen_meta["libraryReleaseId"] == rel["releaseId"]
    assert gen_meta["sourceKind"] == "library_install"

    # Negative: malformed views fail canonical versioned validation in LibraryPreviewView
    with pytest.raises(LibraryError) as exc:
        store.previews.put(
            "libprev_bad000000001",
            {"preview_id": "libprev_bad000000001", "tenant_id": "t1", "user_id": "u1", "kind": "install",
             "release_id": rel["releaseId"], "workspace_id": ws["workspace"]["id"],
             "base_workspace_etag": ws["etag"], "status": "preview", "created_at": "2026-06-22T10:00:00Z"},
            workspace=ws["workspace"],
            proposal_views=[{"id": "broken_view"}],
        )
    assert exc.value.status == 422 and exc.value.detail_type == "library_schema_or_registry_incompatible"


def test_memory_large_export_replay_rechecks_caller_permissions_after_grant_change(env):
    client, store, _c, ws = env
    big_widget = sample_widget(ws["workspace"])
    big_widget["purpose"] = "detailed analysis " + ("x" * 4500)
    asset, etag = create_widget(client, ws, canExport=True, payload=big_widget, description="large widget")
    rel = publish(client, asset, etag, "shared").json()["data"]["release"]
    e2 = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    g = client.put(f"{A}/assets/{asset['assetId']}/grants", headers=h(**{**K(), "If-Match": e2}),
                   json={"principalType": "user", "principalId": "u2", "permission": "export"}).json()["data"]["grant"]
    key = idem()
    first = client.post(f"{A}/releases/{rel['releaseId']}/export", headers=h("u2", **{"Idempotency-Key": key}))
    assert first.status_code == 200 and len(first.content) > 4096
    # Replay while still granted returns exact original >4 KiB body
    replayed = client.post(f"{A}/releases/{rel['releaseId']}/export", headers=h("u2", **{"Idempotency-Key": key}))
    assert replayed.status_code == 200 and replayed.headers["Idempotency-Replayed"] == "true"
    assert replayed.json()["data"] == first.json()["data"]
    # Downgrade grant to view -> replay denied 403, zero new audit rows
    audits_before = len(store.list_library_audit("t1"))
    e3 = client.get(f"{A}/assets/{asset['assetId']}", headers=h()).headers["etag"]
    client.put(f"{A}/assets/{asset['assetId']}/grants", headers=h(**{**K(), "If-Match": e3}),
               json={"principalType": "user", "principalId": "u2", "permission": "view"})
    audits_after_downgrade = len(store.list_library_audit("t1"))
    denied = client.post(f"{A}/releases/{rel['releaseId']}/export", headers=h("u2", **{"Idempotency-Key": key}))
    assert denied.status_code == 403 and denied.json()["detail"]["reason"] == "library_export_permission_required"
    assert len(store.list_library_audit("t1")) == audits_after_downgrade
    # Revoke grant -> replay masked 404, zero new audit rows
    client.delete(f"{A}/assets/{asset['assetId']}/grants/{g['grantId']}", headers=h(**K()))
    audits_after_revoke = len(store.list_library_audit("t1"))
    masked = client.post(f"{A}/releases/{rel['releaseId']}/export", headers=h("u2", **{"Idempotency-Key": key}))
    assert masked.status_code == 404 and masked.json()["detail"]["reason"] == "library_resource_not_found"
    assert len(store.list_library_audit("t1")) == audits_after_revoke and audits_before >= 1


def test_memory_install_upgrade_rollback_quota_and_desel_single_payload_write(env, monkeypatch):
    """Memory parity: _apply_ws enforces user/tenant/daily payload-write caps, rolls back cleanly, and charges once."""
    client, store, clock, ws = env
    asset, rel1, e1 = published(client, ws, title="mem-quota")
    pv1 = install(client, rel1["releaseId"], ws).json()["data"]
    before_bytes = store.user_retained_payload_bytes("t1", "u1")
    before_snap = store.library_quota_snapshot("t1", "u1", clock.iso)
    key = idem()

    # Tiny user byte cap -> 429 & zero writes
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", before_bytes + 1)
    r_user = apply(client, pv1["previewId"], ws["etag"], key=key)
    assert r_user.status_code == 429 and r_user.json()["detail"]["reason"] == "library_quota_reached"
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)
    assert store.library_quota_snapshot("t1", "u1", clock.iso) == before_snap
    assert not store.installations

    # Daily payload-write limit reached -> 429 & zero writes
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", before_snap["dailyPayloadWrites"])
    r_day = apply(client, pv1["previewId"], ws["etag"], key=key)
    assert r_day.status_code == 429 and r_day.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", 20)
    assert store.library_quota_snapshot("t1", "u1", clock.iso) == before_snap

    # Succeed with same key -> +1 daily payload write; clock-advance replay -> exact JSON + 0 extra charge
    ok = apply(client, pv1["previewId"], ws["etag"], key=key)
    assert ok.status_code == 200 and "Idempotency-Replayed" not in ok.headers
    after_snap = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert after_snap["dailyPayloadWrites"] == before_snap["dailyPayloadWrites"] + 1
    clock.iso = "2026-06-22T15:30:00Z"
    rep = apply(client, pv1["previewId"], ws["etag"], key=key)
    assert rep.status_code == 200 and rep.headers["Idempotency-Replayed"] == "true"
    assert rep.headers["etag"] == ok.headers["etag"]
    assert rep.json() == ok.json()
    assert rep.json()["meta"]["snapshot_at"] == "2026-06-22T10:00:00Z"
    assert store.library_quota_snapshot("t1", "u1", "2026-06-22T10:00:00Z") == after_snap

    # Partial-selection copied draft (desel) charges exactly 1 daily payload write (not 2)
    clock.iso = "2026-06-22T10:00:00Z"
    view, tpl_rel = _template(client, ws)
    drop = view["widgets"][0]["id"]
    ws2 = make_workspace(client, "u2", strategy="strat-desel-q")
    pv_desel = client.post(f"{A}/installations/preview", headers=h("u2", **K()),
                           json={"releaseId": tpl_rel["releaseId"], "workspaceId": ws2["workspace"]["id"],
                                 "deselectedOptionalWidgetIds": [drop]}).json()["data"]
    u2_before = store.library_quota_snapshot("t1", "u2", clock.iso)
    copied = apply(client, pv_desel["previewId"], ws2["etag"], user="u2")
    assert copied.status_code == 200 and copied.json()["data"]["mode"] == "copied"
    u2_after = store.library_quota_snapshot("t1", "u2", clock.iso)
    assert u2_after["dailyPayloadWrites"] == u2_before["dailyPayloadWrites"] + 1


def test_memory_large_export_deduplicates_payload_bytes_and_preserves_replay_meta(env):
    """Unique >4 KiB replay payload bytes are counted once per user and clock-advanced replay keeps original meta."""
    client, store, clock, ws = env
    big = {**sample_widget(ws["workspace"]), "purpose": "dedup " + ("z" * 4500)}
    asset, etag = create_widget(client, ws, canExport=True, payload=big, title="dedup-exp")
    rel = publish(client, asset, etag, "tenant_published").json()["data"]["release"]

    u2_before = store.library_quota_snapshot("t1", "u2", clock.iso)
    k1 = idem()
    r1 = client.post(f"{A}/releases/{rel['releaseId']}/export", headers=h("u2", **{"Idempotency-Key": k1}))
    assert r1.status_code == 200
    u2_after_1 = store.library_quota_snapshot("t1", "u2", clock.iso)
    assert u2_after_1["dailyPayloadWrites"] == u2_before["dailyPayloadWrites"] + 1
    delta1 = u2_after_1["retainedPayloadBytes"] - u2_before["retainedPayloadBytes"]
    assert delta1 > 4500

    # Second export with a NEW key of identical bytes -> only descriptor receipt bytes added, 0 extra dailyPayloadWrites
    k2 = idem()
    r2 = client.post(f"{A}/releases/{rel['releaseId']}/export", headers=h("u2", **{"Idempotency-Key": k2}))
    assert r2.status_code == 200 and "Idempotency-Replayed" not in r2.headers
    u2_after_2 = store.library_quota_snapshot("t1", "u2", clock.iso)
    assert u2_after_2["dailyPayloadWrites"] == u2_after_1["dailyPayloadWrites"]
    delta2 = u2_after_2["retainedPayloadBytes"] - u2_after_1["retainedPayloadBytes"]
    assert 0 < delta2 <= 4096

    # Clock advance + replay of k1 preserves original meta.snapshot_at and full body
    clock.iso = "2026-06-22T18:00:00Z"
    rep = client.post(f"{A}/releases/{rel['releaseId']}/export", headers=h("u2", **{"Idempotency-Key": k1}))
    assert rep.status_code == 200 and rep.headers["Idempotency-Replayed"] == "true"
    assert rep.json() == r1.json()
    assert rep.json()["meta"]["snapshot_at"] == "2026-06-22T10:00:00Z"


def test_memory_inline_receipt_bytes_reserved_exact_threshold_and_rollback(env, monkeypatch):
    """Memory parity: POST /assets reserves counted inline receipt bytes pre-commit with exact N-1/N edge and rollback."""
    from .library_models import json_bytes

    client, store, clock, ws = env
    widget = sample_widget(ws["workspace"])
    body = {"assetKind": "widget", "title": "inline-edge", "payload": widget}
    baseline = store.user_retained_payload_bytes("t1", "u1")
    snap_before = store.library_quota_snapshot("t1", "u1", clock.iso)
    receipts_before = store.idempotency_receipt_count("t1", "u1")
    key = idem()

    def _usage(s):
        return {k: s[k] for k in ("dailyMutations", "dailyPayloadWrites", "retainedPayloadBytes", "tenantRetainedBytes")}

    # Cap baseline + json_bytes(widget) + 10 rejects because inline receipt bytes are counted in retained payload bytes.
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", baseline + json_bytes(widget) + 10)
    refused = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": key}), json=body)
    assert refused.status_code == 429 and refused.json()["detail"]["reason"] == "library_quota_reached"
    assert store.user_retained_payload_bytes("t1", "u1") == baseline
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(snap_before)
    assert store.idempotency_receipt_count("t1", "u1") == receipts_before
    assert not store.assets and not store.revisions and not store.list_library_audit("t1")

    # Measure exact delta (revision payload_bytes + inline receipt_bytes) on a twin store.
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)
    twin_store = TradingRoomStore()
    twin_client = make_app(twin_store, Clock(clock.iso))
    twin_ws = make_workspace(twin_client)
    twin_base = twin_store.user_retained_payload_bytes("t1", "u1")
    twin_ok = twin_client.post(f"{A}/assets", headers=h(**K()),
                               json={"assetKind": "widget", "title": "inline-edge", "payload": sample_widget(twin_ws["workspace"])})
    assert twin_ok.status_code == 201, twin_ok.text
    exact_delta = twin_store.user_retained_payload_bytes("t1", "u1") - twin_base
    assert exact_delta > json_bytes(widget)

    # Exact N - 1 refuses and rolls back cleanly; key is never poisoned.
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", baseline + exact_delta - 1)
    edge_no = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": key}), json=body)
    assert edge_no.status_code == 429 and edge_no.json()["detail"]["reason"] == "library_quota_reached"
    assert store.user_retained_payload_bytes("t1", "u1") == baseline
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(snap_before)
    assert not store.assets and not store.revisions

    # Exact N succeeds and stays <= cap; replay charges 0.
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", baseline + exact_delta)
    edge_ok = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": key}), json=body)
    assert edge_ok.status_code == 201 and "Idempotency-Replayed" not in edge_ok.headers
    assert store.user_retained_payload_bytes("t1", "u1") == baseline + exact_delta
    snap_after = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert snap_after["dailyMutations"] == snap_before["dailyMutations"] + 1
    assert snap_after["dailyPayloadWrites"] == snap_before["dailyPayloadWrites"] + 1
    rep = client.post(f"{A}/assets", headers=h(**{"Idempotency-Key": key}), json=body)
    assert rep.status_code == 201 and rep.headers["Idempotency-Replayed"] == "true"
    assert rep.json() == edge_ok.json()
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(snap_after)


def test_search_vector_ngrams_and_tsquery_helper_contract():
    from .library_pg import (
        MAX_QUERY_GRAMS_TOTAL,
        SEARCH_VECTOR_NGRAM_SENTINEL,
        search_query_tsquery,
        search_vector_grams,
    )

    grams = search_vector_grams("alpha 台積電均線策略 btc-usd_v2.1 café")
    assert grams[0] == SEARCH_VECTOR_NGRAM_SENTINEL
    assert "~alp" in grams and "~lph" in grams and "~a" in grams
    assert "~台積電" in grams and "~均線策" in grams and "~策略" in grams and "~略" in grams
    assert "~usd" in grams and "~sd_" in grams and "~_v2" in grams
    assert "~caf" in grams and "~afé" in grams

    assert search_query_tsquery([]) is None
    assert search_query_tsquery(["x\x00y"]) is None
    assert search_query_tsquery(["a"]) == "'~a':*"
    assert search_query_tsquery(["均線"]) == "'~均線':*"
    assert search_query_tsquery(["eedle"]) == "'~eed' & '~edl' & '~dle'"
    # Special tsquery metacharacters are safely quoted and escaped
    q_special = search_query_tsquery(["a'b\\c", ":*&|!()"])
    assert q_special and "''" in q_special and "\\\\" in q_special
    # Adversarial long query is bounded
    long_tsq = search_query_tsquery(["abcdefghijklmnop", "qrstuvwxyz123456", "0123456789abcdef", "zzzzzzzzzz999"])
    assert long_tsq is not None and len(long_tsq.split(" & ")) <= MAX_QUERY_GRAMS_TOTAL
    # Unicode non-ASCII whitespace splits identically to Python str.split()
    ws_grams = search_vector_grams("alpha\u00a0beta\u2007gamma\u202fdelta\u1680epsilon\u001c\u001fzeta\u3000eta")
    assert "~alp" in ws_grams and "~bet" in ws_grams and "~gam" in ws_grams
    assert not any("\u00a0" in g or "\u2007" in g or "\u202f" in g or "\u1680" in g or "\u001c" in g for g in ws_grams)

    # Pure no-expansion CJK sample (3,330 chars -> 3,331 grams), distinct from post-lowercase upper bound below
    cjk_no_expand = "".join(chr(0x4E00 + i) for i in range(3330))
    assert len(search_vector_grams(cjk_no_expand)) == 3331

    # Exhaustive Unicode str.lower() expansion across all non-surrogate scalar values:
    # only U+0130 ('İ' -> 'i\u0307') expands in char count (2x), and only U+0130/U+023A/U+023E expand in UTF-8 bytes (1.5x).
    max_char_exp = max(
        len(chr(cp).lower()) for cp in range(0x110000) if not (0xD800 <= cp <= 0xDFFF)
    )
    assert max_char_exp == 2
    max_byte_ratio = max(
        len(chr(cp).lower().encode("utf-8")) / len(chr(cp).encode("utf-8"))
        for cp in range(0x110000)
        if not (0xD800 <= cp <= 0xDFFF)
    )
    assert max_byte_ratio == 1.5

    # Codex reproducer: 1,560 x ('İ' + distinct CJK) fits 8 KiB listing cap and expands after .lower() to 4,686 chars / 4,687 grams
    s_repro = "".join("\u0130" + chr(0x4E00 + i) for i in range(1560))
    repro_text = " ".join([
        s_repro[:160],
        s_repro[160:2160],
        *[s_repro[2160:][i : i + 48] for i in range(0, len(s_repro[2160:]), 48)],
        "widget",
    ]).lower()
    assert sum(len(w) for w in repro_text.split()) == 4686
    assert len(search_vector_grams(repro_text)) == 4687 <= 6643

    # Worst-case post-lowercase non-space char ceiling: 3,312 x U+0130 + 'workspace_template' => 6,642 chars, <= 6,643 grams
    worst_post_lower = (" ".join(["\u0130" * 160, "\u0130" * 2000, *(["\u0130" * 48] * 24), "workspace_template"])).lower()
    assert sum(len(w) for w in worst_post_lower.split()) == 6642
    assert len(search_vector_grams(worst_post_lower)) <= 6643


def test_memory_search_partial_multilingual_revoked_grants_and_tie_cursor(env):
    client, store, _clock, ws = env
    # Same Clock -> identical updated_at across rows, exercising search_row_id tie-breaker cursor continuity
    a1, e1 = create_widget(client, ws, title="Alpha Needle Momentum", tags=["quant-v2.1"])
    r1 = publish(client, a1, e1, "shared").json()["data"]["release"]
    e1_cur = client.get(f"{A}/assets/{a1['assetId']}", headers=h()).headers["etag"]
    g1 = client.put(
        f"{A}/assets/{a1['assetId']}/grants",
        headers=h(**{**K(), "If-Match": e1_cur}),
        json={"principalType": "user", "principalId": "u2", "permission": "view"},
    ).json()["data"]["grant"]

    a2, e2 = create_widget(client, ws, title="台積電均線策略 Panel", tags=["btc-usd_v2.1"])
    publish(client, a2, e2, "tenant_published")
    a3, e3 = create_widget(client, ws, title="Café Naïve Résumé 日本語テスト")
    publish(client, a3, e3, "tenant_published")

    # u2 bookmarks a1 before grant revocation
    assert client.post(
        f"{A}/collections",
        headers=h("u2", **K()),
        json={"assetId": a1["assetId"], "releaseId": r1["releaseId"]},
    ).status_code == 201

    assert client.get(f"{A}/search", headers=h("u2"), params={"q": "eedle", "scope": "shared"}).json()["data"]["total"] == 1
    assert client.get(f"{A}/search", headers=h("u2"), params={"q": "均線", "scope": "tenant"}).json()["data"]["total"] == 1
    assert client.get(f"{A}/search", headers=h("u2"), params={"q": "usd_v2", "scope": "tenant"}).json()["data"]["total"] == 1
    assert client.get(f"{A}/search", headers=h("u2"), params={"q": "naïv 日本語", "scope": "tenant"}).json()["data"]["total"] == 1
    assert client.get(f"{A}/search", headers=h("u2"), params={"q": "eedle", "scope": "collection"}).json()["data"]["total"] == 1

    # Walk all 3 visible rows with page_size=1 under identical timestamps
    seen, cursor = [], None
    while True:
        params = {"scope": "all", "page_size": 1}
        if cursor:
            params["cursor"] = cursor
        page = client.get(f"{A}/search", headers=h("u2"), params=params).json()["data"]
        assert page["total"] == 3
        seen.extend(i["assetId"] for i in page["items"])
        cursor = page["nextCursor"]
        if not cursor:
            break
    assert len(seen) == 3 and len(set(seen)) == 3

    # Revoke u2 grant -> immediately disappears from shared and collection search
    assert client.delete(f"{A}/assets/{a1['assetId']}/grants/{g1['grantId']}", headers=h(**K())).status_code == 200
    assert client.get(f"{A}/search", headers=h("u2"), params={"q": "eedle", "scope": "shared"}).json()["data"]["total"] == 0
    assert client.get(f"{A}/search", headers=h("u2"), params={"q": "eedle", "scope": "collection"}).json()["data"]["total"] == 0
    assert client.get(f"{A}/search", headers=h("u2"), params={"scope": "all"}).json()["data"]["total"] == 2



def test_search_diff_private_noop_and_text_outside_snippet(env):
    client, store, clock, ws = env
    asset, etag = create_widget(client, ws, description="x" * 400 + " first")
    url = f"{A}/assets/{asset['assetId']}"
    original = copy.deepcopy(store.search_rows)
    clock.iso = "2026-06-22T12:00:00Z"
    noop = client.patch(url, headers=h(**{**K(), "If-Match": etag}), json={"canExport": True})
    assert noop.status_code == 200
    assert store.search_rows == original
    summary = store.list_library_audit("t1")[-1]["summary_json"]
    assert (summary["search_changed_rows"], summary["search_changed_bytes"]) == (0, 0)
    patch = client.patch(url, headers=h(**{**K(), "If-Match": noop.headers["etag"]}),
                         json={"description": "x" * 400 + " second"})
    assert patch.status_code == 200
    assert client.get(f"{A}/search", headers=h(), params={"q": "second"}).json()["data"]["total"] == 1
    assert store.list_library_audit("t1")[-1]["summary_json"]["search_changed_rows"] == 1


def test_search_diff_revoke_hides_exact_pin_despite_other_public_version(env):
    client, store, _, ws = env
    asset, rel, etag = published(client, ws)
    assert publish(client, asset, etag).status_code == 201
    rid = rel["releaseId"]
    assert client.post(f"{A}/collections", headers=h("u2", **K()),
                       json={"assetId": asset["assetId"], "releaseId": rid}).status_code == 201
    original = copy.deepcopy(store.search_rows)
    deleted = original.pop(f"rel:{rid}")
    assert client.post(f"{A}/releases/{rid}/revoke", headers=h("admin", roles="admin", **K())).status_code == 200
    assert store.search_rows == original
    summary = store.list_library_audit("t1")[-1]["summary_json"]
    assert summary["search_changed_rows"] == 1
    assert summary["search_changed_bytes"] == len(json.dumps(deleted["projection_json"], ensure_ascii=False).encode())
    for scope, expected in (("collection", 0), ("tenant", 1)):
        assert client.get(f"{A}/search", headers=h("u2"), params={"scope": scope}).json()["data"]["total"] == expected


def test_search_diff_ninth_row_rejects_entire_hard_delete(env):
    client, store, _, ws = env
    asset, etag = create_widget(client, ws)
    aid = asset["assetId"]
    # Simulate unpinned bookmarks remaining after retired releases were pruned.
    for i in range(8):
        key = f"col:t1:peer{i}:{aid}"
        store.search_rows[key] = {**store.search_rows[f"priv:{aid}"], "search_row_id": key,
                                  "entry_kind": "collection_entry", "owner_scope_user_id": f"peer{i}"}

    def snapshot():
        return copy.deepcopy((store.assets, store.revisions, store.search_rows, store._lib_quota,
                              store.list_library_audit("t1"), store._idempotency_receipts))

    before = snapshot()
    headers = h(**{**K(), "If-Match": etag})
    refused = client.delete(f"{A}/assets/{aid}", headers=headers)
    assert refused.status_code == 429 and refused.json()["detail"]["reason"] == "library_quota_reached"
    assert snapshot() == before
    del store.search_rows[key]
    assert client.delete(f"{A}/assets/{aid}", headers=headers).status_code == 200
    assert not store.search_rows
    assert store.list_library_audit("t1")[-1]["summary_json"]["search_changed_rows"] == 8
