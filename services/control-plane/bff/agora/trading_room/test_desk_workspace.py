"""Tests for BFF-AGORA-DESK-WORKSPACE-HOLDINGS-20261209.

Covers:
  - AC1: GET /bff/agora/trading-room/workspaces/lookup without strategy_id
    returns 200 with deterministic per-(tenant, user) desk workspace, schema-
    valid, matching ETag, 1 view with 1 visible position_action_queue widget
    validated against pinned widget registries (v2 & v3).
  - AC2: Reading the desk workspace never writes (0 workspace rows, 0 version
    rows, identical ETag across repeated GETs even as clock advances).
  - AC3: PATCH /bff/agora/trading-room/workspaces/{desk_id}/layout with the
    default ETag persists the desk workspace and 1 version atomically with full
    idempotency, CAS, ETag, hide/restore, and foreign tenant/user 403 refusal.
  - AC4: New strategy workspace proposals from _generate_workspace_proposal
    include 1 visible position_action_queue widget in the first view; persisted
    legacy strategy workspaces lacking position_action_queue get one added to
    the first view on read only (not persisted until next mutation), while a
    trader-hidden (visible=False) position_action_queue stays hidden.
  - AC5: Workspace versions written through the layout path are capped per
    workspace (MAX_WORKSPACE_VERSIONS = 50 >= 20), pruning the oldest on write.
  - AC6: Rollback safety: a pre-change reader loading a store snapshot that
    contains a persisted desk workspace continues serving strategy workspaces
    and lists without error.
  - AC7: Unchanged Agora contract bundle schema (v1.7) validates every desk
    workspace, version record, and updated strategy proposal.
"""
from __future__ import annotations

import copy
import json
import threading
from typing import Any, Dict

import pytest

from services.control_plane.bff.agora.trading_room.library_test_support import (
    Clock,
    NONE_ETAG,
    h,
    idem,
    make_app,
    make_workspace,
)
from services.control_plane.bff.agora.trading_room.routes.common import (
    DESK_POSITION_ACTION_QUEUE_WIDGET_ID,
    DESK_WORKSPACE_DEFAULT_VIEW_ID,
    DESK_WORKSPACE_STRATEGY_ID,
    DESK_WORKSPACE_STRATEGY_VERSION,
    POSITION_ACTION_QUEUE_WIDGET_TYPE,
    _desk_workspace_id,
    _generate_workspace_proposal,
    _load_pinned_widget_registry,
    _normalize_views_legacy_data_availability,
    _placement,
    _validate_widget,
    _widget,
    _workspace_etag,
)
from services.control_plane.bff.agora.trading_room.store import (
    PostgresTradingRoomStore,
    TradingRoomStore,
)
from services.control_plane.bff.agora.trading_room.test_trading_room import (
    _workspace_schema_validate,
)
from integrations.openclaw.skills.agora.trading_room_workspace import (
    InstalledWorkspaceTemplateInput,
)

WS = "/bff/agora/trading-room/workspaces"


def _tenant_headers(tenant: str, user: str, **extra: str) -> Dict[str, str]:
    return h(user=user, tenant=tenant, **extra)


def _make_multi_tenant_app(store: TradingRoomStore, clock: Clock | None = None):
    return make_app(store, clock or Clock())


# ---------------------------------------------------------------------------
# AC1 & AC2: Default desk workspace lookup, deterministic id, zero writes
# ---------------------------------------------------------------------------


def test_desk_workspace_lookup_without_strategy_id_is_deterministic_valid_and_read_only():
    store = TradingRoomStore()
    clock = Clock()
    client = _make_multi_tenant_app(store, clock)

    # First lookup with no strategy_id
    r1 = client.get(f"{WS}/lookup", headers=_tenant_headers("t1", "u1"))
    assert r1.status_code == 200, r1.text
    body1 = r1.json()
    ws1 = body1["data"]
    etag1 = r1.headers["etag"]

    assert ws1["id"] == _desk_workspace_id("t1", "u1")
    assert ws1["userId"] == "u1"
    assert ws1["strategyId"] == DESK_WORKSPACE_STRATEGY_ID
    assert ws1["strategyVersion"] == DESK_WORKSPACE_STRATEGY_VERSION
    assert ws1["dashboardVersion"] == 1
    assert ws1["activeViewId"] == DESK_WORKSPACE_DEFAULT_VIEW_ID
    assert etag1 == _workspace_etag(ws1)
    assert body1["meta"]["etag"] == etag1
    assert body1["meta"]["workspace_id"] == ws1["id"]
    assert "strategy_id" not in body1["meta"]

    # Exact schema validity (AC1 & AC7)
    _workspace_schema_validate(ws1)

    # One view with one visible position_action_queue widget
    assert len(ws1["views"]) == 1
    view = ws1["views"][0]
    assert view["id"] == DESK_WORKSPACE_DEFAULT_VIEW_ID
    assert view["widgetCount"] == 1
    assert len(view["widgets"]) == 1
    widget = view["widgets"][0]
    assert widget["id"] == DESK_POSITION_ACTION_QUEUE_WIDGET_ID
    assert widget["widgetType"] == POSITION_ACTION_QUEUE_WIDGET_TYPE
    assert widget["visible"] is True
    assert widget["sensitivity"] == "broker_sensitive"

    # Passes existing _validate_widget against both pinned v2 and v3 registries
    now = clock()
    assert _validate_widget(widget, now=now, require_data_availability=True, registry_version="widget_registry.v2") == []
    assert _validate_widget(widget, now=now, require_data_availability=True, registry_version="widget_registry.v3") == []

    # Blank strategy_id query parameter also returns the desk workspace
    r_blank = client.get(f"{WS}/lookup?strategy_id=", headers=_tenant_headers("t1", "u1"))
    assert r_blank.status_code == 200
    assert r_blank.headers["etag"] == etag1
    assert r_blank.json()["data"] == ws1

    # Direct GET /workspaces/{desk_id} and GET /versions also work read-only
    r_direct = client.get(f"{WS}/{ws1['id']}", headers=_tenant_headers("t1", "u1"))
    assert r_direct.status_code == 200
    assert r_direct.headers["etag"] == etag1
    assert r_direct.json()["data"] == ws1

    r_vers = client.get(f"{WS}/{ws1['id']}/versions", headers=_tenant_headers("t1", "u1"))
    assert r_vers.status_code == 200
    assert r_vers.json()["data"] == []

    # AC2: Repeated GET after clock advances returns exact same ETag and writes NOTHING
    clock.iso = "2026-12-09T18:45:00Z"
    r2 = client.get(f"{WS}/lookup", headers=_tenant_headers("t1", "u1"))
    assert r2.status_code == 200
    assert r2.headers["etag"] == etag1
    assert r2.json()["data"] == ws1
    assert store._workspaces == {}
    assert store._workspace_versions == {}

    # Deterministic per (tenant, user): different user or different tenant gets distinct id
    r_u2 = client.get(f"{WS}/lookup", headers=_tenant_headers("t1", "u2"))
    r_t2 = client.get(f"{WS}/lookup", headers=_tenant_headers("t2", "u1"))
    assert r_u2.status_code == 200 and r_t2.status_code == 200
    assert r_u2.json()["data"]["id"] == _desk_workspace_id("t1", "u2")
    assert r_t2.json()["data"]["id"] == _desk_workspace_id("t2", "u1")
    assert len({ws1["id"], r_u2.json()["data"]["id"], r_t2.json()["data"]["id"]}) == 3
    assert store._workspaces == {}
    assert store._workspace_versions == {}


# ---------------------------------------------------------------------------
# AC3: First PATCH persists desk workspace + 1 version; ETag, idempotency, ACL
# ---------------------------------------------------------------------------


def test_desk_workspace_first_patch_persists_with_etag_idempotency_and_hide_restore():
    store = TradingRoomStore()
    clock = Clock()
    client = _make_multi_tenant_app(store, clock)
    headers_u1 = _tenant_headers("t1", "u1")

    default_resp = client.get(f"{WS}/lookup", headers=headers_u1)
    assert default_resp.status_code == 200
    desk_id = default_resp.json()["data"]["id"]
    default_etag = default_resp.headers["etag"]

    move_body = {
        "operations": [
            {
                "kind": "move_widget",
                "widgetId": DESK_POSITION_ACTION_QUEUE_WIDGET_ID,
                "payload": {"x": 2, "y": 1},
            }
        ]
    }

    # Missing If-Match -> 428
    missing = client.patch(
        f"{WS}/{desk_id}/layout",
        headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": idem()}),
        json=move_body,
    )
    assert missing.status_code == 428
    assert missing.json()["detail"]["reason"] == "missing_if_match"
    assert store._workspaces == {}

    # Wrong If-Match -> 412 (does not poison idempotency key or persist)
    key1 = idem()
    wrong = client.patch(
        f"{WS}/{desk_id}/layout",
        headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": key1, "If-Match": '"tr-workspace:wrong"'}),
        json=move_body,
    )
    assert wrong.status_code == 412
    assert wrong.json()["detail"]["reason"] == "workspace_etag_mismatch"
    assert store._workspaces == {}
    assert store._workspace_versions == {}

    # Valid first PATCH with default ETag -> 200, persists desk workspace + 1 version
    first = client.patch(
        f"{WS}/{desk_id}/layout",
        headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": key1, "If-Match": default_etag}),
        json=move_body,
    )
    assert first.status_code == 200, first.text
    assert "Idempotency-Replayed" not in first.headers
    persisted = first.json()["data"]
    etag_v2 = first.headers["etag"]
    assert persisted["id"] == desk_id
    assert persisted["dashboardVersion"] == 2
    assert persisted["generatedBy"] == "user_modified"
    widget_v2 = persisted["views"][0]["widgets"][0]
    assert widget_v2["placement"]["x"] == 2
    assert widget_v2["placement"]["y"] == 1
    assert etag_v2 != default_etag
    _workspace_schema_validate(persisted)

    # Exactly 1 workspace record and 1 version record persisted
    assert desk_id in store._workspaces
    versions = store.list_workspace_version_records(desk_id, tenant_id="t1", user_id="u1")
    assert len(versions) == 1
    assert versions[0]["dashboardVersion"] == 2
    _workspace_schema_validate(versions[0])

    # Idempotent replay with same key & payload returns exact snapshot with 0 new versions
    replay = client.patch(
        f"{WS}/{desk_id}/layout",
        headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": key1, "If-Match": default_etag}),
        json=move_body,
    )
    assert replay.status_code == 200
    assert replay.headers.get("Idempotency-Replayed") == "true"
    assert replay.headers["etag"] == etag_v2
    assert replay.json()["data"] == persisted
    assert len(store.list_workspace_version_records(desk_id, tenant_id="t1", user_id="u1")) == 1

    # Same key with different payload -> 409 idempotency_payload_mismatch
    conflict = client.patch(
        f"{WS}/{desk_id}/layout",
        headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": key1, "If-Match": default_etag}),
        json={
            "operations": [
                {
                    "kind": "move_widget",
                    "widgetId": DESK_POSITION_ACTION_QUEUE_WIDGET_ID,
                    "payload": {"x": 4, "y": 2},
                }
            ]
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["reason"] == "idempotency_payload_mismatch"

    # New key with stale default ETag -> 412 workspace_etag_mismatch
    stale = client.patch(
        f"{WS}/{desk_id}/layout",
        headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": idem(), "If-Match": default_etag}),
        json=move_body,
    )
    assert stale.status_code == 412
    assert stale.json()["detail"]["reason"] == "workspace_etag_mismatch"
    assert stale.json()["detail"]["details_extra"]["current_etag"] == etag_v2
    assert stale.json()["detail"]["details_extra"]["current_version"] == 2

    # Subsequent GET /lookup and GET /{desk_id} return persisted layout & ETag
    after_lookup = client.get(f"{WS}/lookup", headers=headers_u1)
    assert after_lookup.status_code == 200
    assert after_lookup.headers["etag"] == etag_v2
    assert after_lookup.json()["data"] == persisted

    # Hide widget (remove_widget sets visible=False) and verify it stays hidden on GET
    hide = client.patch(
        f"{WS}/{desk_id}/layout",
        headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": idem(), "If-Match": etag_v2}),
        json={
            "operations": [
                {"kind": "remove_widget", "widgetId": DESK_POSITION_ACTION_QUEUE_WIDGET_ID, "payload": {}}
            ]
        },
    )
    assert hide.status_code == 200, hide.text
    assert hide.json()["data"]["views"][0]["widgets"][0]["visible"] is False

    after_hide = client.get(f"{WS}/lookup", headers=headers_u1)
    assert after_hide.status_code == 200
    assert len(after_hide.json()["data"]["views"][0]["widgets"]) == 1
    assert after_hide.json()["data"]["views"][0]["widgets"][0]["visible"] is False

    # Restore widget (add_registered_widget with widgetId) sets visible=True
    restore = client.patch(
        f"{WS}/{desk_id}/layout",
        headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": idem(), "If-Match": hide.headers["etag"]}),
        json={
            "operations": [
                {"kind": "add_registered_widget", "payload": {"widgetId": DESK_POSITION_ACTION_QUEUE_WIDGET_ID}}
            ]
        },
    )
    assert restore.status_code == 200, restore.text
    assert restore.json()["data"]["views"][0]["widgets"][0]["visible"] is True


def test_desk_workspace_concurrent_first_patch_race_persists_exactly_one():
    store = TradingRoomStore()
    client = _make_multi_tenant_app(store, Clock())
    default_resp = client.get(f"{WS}/lookup", headers=_tenant_headers("t1", "u1"))
    desk_id = default_resp.json()["data"]["id"]
    default_etag = default_resp.headers["etag"]

    barrier = threading.Barrier(2, timeout=10)
    original = store.commit_workspace_mutation

    def gated(**kw):
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        return original(**kw)

    store.commit_workspace_mutation = gated  # type: ignore[method-assign]
    out: list[Any] = [None, None]

    def call(idx: int, x: int):
        out[idx] = client.patch(
            f"{WS}/{desk_id}/layout",
            headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": idem(), "If-Match": default_etag}),
            json={
                "operations": [
                    {
                        "kind": "move_widget",
                        "widgetId": DESK_POSITION_ACTION_QUEUE_WIDGET_ID,
                        "payload": {"x": x, "y": 1},
                    }
                ]
            },
        )

    threads = [threading.Thread(target=call, args=(0, 1)), threading.Thread(target=call, args=(1, 3))]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
    finally:
        del store.commit_workspace_mutation

    assert sorted(r.status_code for r in out) == [200, 412]
    assert len(store.list_workspace_version_records(desk_id, tenant_id="t1", user_id="u1")) == 1


def test_desk_workspace_foreign_user_and_tenant_get_same_403_refusal_as_strategy_workspace():
    store = TradingRoomStore()
    client = _make_multi_tenant_app(store, Clock())

    # Reference foreign strategy workspace refusal for comparison
    prop = client.post(
        "/bff/agora/strategies/strat-ref/trading-room/proposals",
        headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": idem()}),
        json={"strategyVersion": "V1"},
    )
    assert prop.status_code == 201, prop.text
    acc = client.post(
        f"/bff/agora/strategies/strat-ref/trading-room/proposals/{prop.json()['data']['proposalId']}/accept",
        headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": idem(), "If-Match": NONE_ETAG}),
        json={"expectedStatus": "preview"},
    )
    assert acc.status_code == 200, acc.text
    strat_ws_id = acc.json()["data"]["workspace"]["id"]
    strat_etag = acc.headers["etag"]

    ref_foreign_get = client.get(f"{WS}/{strat_ws_id}", headers=_tenant_headers("t1", "u2"))
    ref_foreign_patch = client.patch(
        f"{WS}/{strat_ws_id}/layout",
        headers=_tenant_headers("t1", "u2", **{"Idempotency-Key": idem(), "If-Match": strat_etag}),
        json={"operations": [{"kind": "remove_widget", "widgetId": "overview_candidate_funnel", "payload": {}}]},
    )
    assert ref_foreign_get.status_code == 403
    assert ref_foreign_patch.status_code == 403
    expected_reason = ref_foreign_patch.json()["detail"]["reason"]
    assert expected_reason == "cross_user_workspace_access_forbidden"

    # Alice's desk workspace (unpersisted first, then persisted)
    alice_desk = client.get(f"{WS}/lookup", headers=_tenant_headers("t1", "u1"))
    alice_desk_id = alice_desk.json()["data"]["id"]
    alice_desk_etag = alice_desk.headers["etag"]
    patch_body = {
        "operations": [
            {"kind": "move_widget", "widgetId": DESK_POSITION_ACTION_QUEUE_WIDGET_ID, "payload": {"x": 1, "y": 0}}
        ]
    }

    # Unpersisted desk workspace: foreign user (same tenant) AND foreign tenant (same user) -> 403
    for foreign_headers in (_tenant_headers("t1", "u2"), _tenant_headers("t2", "u1")):
        fg = client.get(f"{WS}/{alice_desk_id}", headers=foreign_headers)
        assert fg.status_code == 403
        assert fg.json()["detail"]["reason"] == expected_reason

        fp = client.patch(
            f"{WS}/{alice_desk_id}/layout",
            headers={**foreign_headers, "Idempotency-Key": idem(), "If-Match": alice_desk_etag},
            json=patch_body,
        )
        assert fp.status_code == 403
        assert fp.json()["detail"]["reason"] == expected_reason

    assert alice_desk_id not in store._workspaces

    # Persist Alice's desk workspace, then verify foreign user & foreign tenant STILL get 403
    alice_save = client.patch(
        f"{WS}/{alice_desk_id}/layout",
        headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": idem(), "If-Match": alice_desk_etag}),
        json=patch_body,
    )
    assert alice_save.status_code == 200
    persisted_etag = alice_save.headers["etag"]

    for foreign_headers in (_tenant_headers("t1", "u2"), _tenant_headers("t2", "u1")):
        fg = client.get(f"{WS}/{alice_desk_id}", headers=foreign_headers)
        assert fg.status_code == 403
        assert fg.json()["detail"]["reason"] == expected_reason

        fp = client.patch(
            f"{WS}/{alice_desk_id}/layout",
            headers={**foreign_headers, "Idempotency-Key": idem(), "If-Match": persisted_etag},
            json=patch_body,
        )
        assert fp.status_code == 403
        assert fp.json()["detail"]["reason"] == expected_reason


# ---------------------------------------------------------------------------
# AC4: Strategy proposal default & read-only normalization + hidden preserved
# ---------------------------------------------------------------------------


def test_generate_workspace_proposal_includes_visible_position_action_queue_in_first_view():
    now = "2026-12-09T15:00:00Z"
    _entries, checksum_v2 = _load_pinned_widget_registry("widget_registry.v2")

    # 1. Default lens (winner_branch) and alternate lens (breakout_momentum)
    for lens_id in (None, "breakout_momentum"):
        gen = _generate_workspace_proposal(
            strategy_id="strat-ac4",
            strategy_version="V2",
            proposal_id=f"trp_{lens_id or 'default'}",
            now=now,
            personalization_hints={},
            evidence_refs=["ev-001"],
            data_freshness={},
            trading_room_ready=True,
            strategy_lens=lens_id,
        )
        assert gen.status == "completed" and gen.proposal is not None
        _workspace_schema_validate(gen.proposal)
        first_view = gen.proposal["views"][0]
        paq_widgets = [
            w for w in first_view["widgets"] if w["widgetType"] == POSITION_ACTION_QUEUE_WIDGET_TYPE
        ]
        assert len(paq_widgets) == 1
        assert paq_widgets[0]["visible"] is True
        assert first_view["widgetCount"] == len(first_view["widgets"])
        assert _validate_widget(paq_widgets[0], now=now, require_data_availability=True) == []

    # 2. Installed Library template without position_action_queue
    template = InstalledWorkspaceTemplateInput(
        template_id="tmpl-no-holdings",
        release_id="librel_no_holdings_1_0_0",
        release_version="1.0.0",
        registry_version="widget_registry.v2",
        registry_checksum=checksum_v2,
        publication_state="published",
        views=(
            {
                "id": "custom_first_view",
                "title": "Custom First View",
                "purpose": "Monitor signals.",
                "order": 1,
                "layoutTemplate": "custom_grid",
                "rationale": "Template without holdings widget.",
                "widgets": [
                    _widget(
                        wid="tpl_sig_queue",
                        widget_type="signal_decision_queue",
                        title="Decision Queue",
                        purpose="Review signals.",
                        why_included="Core signal queue.",
                        data_source="agora.trading.events",
                        chart_kind="table",
                        placement=_placement(0, 0, 6, 4),
                        interactions=["open_strategy", "request_widget_revision"],
                    )
                ],
            },
        ),
    )
    tpl_gen = _generate_workspace_proposal(
        strategy_id="strat-tpl",
        strategy_version="V1",
        proposal_id="trp_tpl_paq",
        now=now,
        personalization_hints={},
        evidence_refs=[],
        data_freshness={},
        trading_room_ready=True,
        installed_template=template,
    )
    assert tpl_gen.status == "completed" and tpl_gen.proposal is not None
    _workspace_schema_validate(tpl_gen.proposal)
    tpl_first = tpl_gen.proposal["views"][0]
    paq_tpl = [w for w in tpl_first["widgets"] if w["widgetType"] == POSITION_ACTION_QUEUE_WIDGET_TYPE]
    assert len(paq_tpl) == 1 and paq_tpl[0]["visible"] is True
    assert tpl_first["widgetCount"] == len(tpl_first["widgets"]) == 2
    assert _validate_widget(paq_tpl[0], now=now, require_data_availability=True) == []


def test_persisted_strategy_workspace_without_holdings_normalizes_on_read_only_and_preserves_hidden():
    store = TradingRoomStore()
    clock = Clock()
    client = _make_multi_tenant_app(store, clock)
    headers = _tenant_headers("t1", "u1")

    # Seed a realistic persisted strategy workspace with NO position_action_queue in any view
    # (and a legacy "complete" dataAvailability to prove both run in the same read path).
    ws_id = "trw_legacy_no_paq"
    raw_widget = _widget(
        wid="overview_decision_queue",
        widget_type="signal_decision_queue",
        title="Decision Queue",
        purpose="Review pending strategy decisions.",
        why_included="Primary decision queue.",
        data_source="agora.trading.events",
        chart_kind="table",
        placement=_placement(0, 0, 6, 4),
        interactions=["open_strategy", "request_widget_revision"],
        query_filters={"strategyId": "strat-legacy", "strategyVersion": "V1"},
    )
    raw_widget["dataAvailability"] = "complete"
    raw_workspace = {
        "id": ws_id,
        "userId": "u1",
        "strategyId": "strat-legacy",
        "strategyVersion": "V1",
        "dashboardVersion": 1,
        "activeViewId": "strategy_overview",
        "views": [
            {
                "id": "strategy_overview",
                "viewKind": "strategy_overview",
                "title": "Strategy Overview",
                "titleKey": "agora.tradingRoom.views.strategy_overview.title",
                "purpose": "Overview",
                "purposeKey": "agora.tradingRoom.views.strategy_overview.purpose",
                "order": 1,
                "layoutTemplate": "winner_branch_overview_grid",
                "widgetCount": 1,
                "rationale": "Legacy persisted workspace before position_action_queue default.",
                "rationaleKey": "agora.tradingRoom.views.strategy_overview.rationale",
                "dataAvailability": "complete",
                "warnings": [],
                "warningCodes": [],
                "widgets": [raw_widget],
            }
        ],
        "status": "active",
        "generatedBy": "trading_servant",
        "createdAt": "2026-12-01T09:00:00Z",
        "updatedAt": "2026-12-01T09:00:00Z",
    }
    store.upsert_workspace(raw_workspace, tenant_id="t1", user_id="u1")

    # All three read endpoints return normalized dataAvailability AND one visible position_action_queue in views[0]
    read_urls = (
        f"{WS}/{ws_id}",
        f"{WS}/lookup?strategy_id=strat-legacy",
        "/bff/agora/strategies/strat-legacy/trading-room/workspace",
    )
    etags = []
    for url in read_urls:
        resp = client.get(url, headers=headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        _workspace_schema_validate(data)
        first_view = data["views"][0]
        assert first_view["dataAvailability"] == "full"
        assert first_view["widgets"][0]["dataAvailability"] == "full"
        paq_list = [w for w in first_view["widgets"] if w["widgetType"] == POSITION_ACTION_QUEUE_WIDGET_TYPE]
        assert len(paq_list) == 1
        assert paq_list[0]["visible"] is True
        assert first_view["widgetCount"] == 2
        etags.append(resp.headers["etag"])
    assert len(set(etags)) == 1
    read_etag = etags[0]

    # Read MUST NOT persist to the store or create version rows
    stored_raw = store._workspaces[ws_id]["workspace"]
    assert len(stored_raw["views"][0]["widgets"]) == 1
    assert not any(
        w["widgetType"] == POSITION_ACTION_QUEUE_WIDGET_TYPE for w in stored_raw["views"][0]["widgets"]
    )
    assert store._workspace_versions.get(ws_id, []) == []

    # Trader hides the read-added position_action_queue widget via PATCH /layout with the read ETag
    paq_id = client.get(f"{WS}/{ws_id}", headers=headers).json()["data"]["views"][0]["widgets"][1]["id"]
    hide_resp = client.patch(
        f"{WS}/{ws_id}/layout",
        headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": idem(), "If-Match": read_etag}),
        json={"operations": [{"kind": "remove_widget", "widgetId": paq_id, "payload": {}}]},
    )
    assert hide_resp.status_code == 200, hide_resp.text
    hidden_ws = hide_resp.json()["data"]
    assert hidden_ws["dashboardVersion"] == 2
    paq_after_hide = [
        w for v in hidden_ws["views"] for w in v["widgets"] if w["widgetType"] == POSITION_ACTION_QUEUE_WIDGET_TYPE
    ]
    assert len(paq_after_hide) == 1
    assert paq_after_hide[0]["visible"] is False

    # Subsequent reads MUST keep the trader-hidden position_action_queue hidden and add NO duplicate
    for url in read_urls:
        after_resp = client.get(url, headers=headers)
        assert after_resp.status_code == 200
        paq_after = [
            w
            for v in after_resp.json()["data"]["views"]
            for w in v["widgets"]
            if w["widgetType"] == POSITION_ACTION_QUEUE_WIDGET_TYPE
        ]
        assert len(paq_after) == 1
        assert paq_after[0]["visible"] is False


def test_persisted_strategy_workspace_with_hidden_holdings_in_later_view_stays_hidden():
    store = TradingRoomStore()
    client = _make_multi_tenant_app(store, Clock())
    headers = _tenant_headers("t1", "u1")

    # Build a persisted workspace where position_action_queue exists ONLY in view 2 and is visible=False
    ws = make_workspace(client, strategy="strat-v2-hidden")["workspace"]
    # Remove the view-1 position_action_queue to simulate a pre-change workspace that only had it in view 6
    ws["views"][0]["widgets"] = [
        w for w in ws["views"][0]["widgets"] if w["widgetType"] != POSITION_ACTION_QUEUE_WIDGET_TYPE
    ]
    ws["views"][0]["widgetCount"] = len(ws["views"][0]["widgets"])
    found_later = False
    for view in ws["views"][1:]:
        for widget in view["widgets"]:
            if widget["widgetType"] == POSITION_ACTION_QUEUE_WIDGET_TYPE:
                widget["visible"] = False
                found_later = True
    assert found_later is True
    store.upsert_workspace(ws, tenant_id="t1", user_id="u1")

    resp = client.get(f"{WS}/{ws['id']}", headers=headers)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert not any(
        w["widgetType"] == POSITION_ACTION_QUEUE_WIDGET_TYPE for w in data["views"][0]["widgets"]
    )
    later_paq = [
        w
        for v in data["views"][1:]
        for w in v["widgets"]
        if w["widgetType"] == POSITION_ACTION_QUEUE_WIDGET_TYPE
    ]
    assert len(later_paq) == 1 and later_paq[0]["visible"] is False


# ---------------------------------------------------------------------------
# AC5: Per-workspace version cap (N = 50 >= 20), oldest pruned on write
# ---------------------------------------------------------------------------


def test_workspace_versions_are_capped_and_prune_oldest_on_layout_write():
    assert TradingRoomStore.MAX_WORKSPACE_VERSIONS >= 20
    cap = TradingRoomStore.MAX_WORKSPACE_VERSIONS

    store = TradingRoomStore()
    clock = Clock()
    client = _make_multi_tenant_app(store, clock)
    headers = _tenant_headers("t1", "u1")

    # Verify cap on desk workspace through PATCH /layout
    desk_resp = client.get(f"{WS}/lookup", headers=headers)
    desk_id = desk_resp.json()["data"]["id"]
    etag = desk_resp.headers["etag"]

    total_mutations = cap + 5
    for idx in range(total_mutations):
        # Advance UTC day every 15 mutations so SD §1.6's 20/day replay-payload cap does not mask version pruning.
        clock.iso = f"2026-06-{22 + (idx // 15):02d}T10:00:00Z"
        patch = client.patch(
            f"{WS}/{desk_id}/layout",
            headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": idem(), "If-Match": etag}),
            json={
                "operations": [
                    {
                        "kind": "move_widget",
                        "widgetId": DESK_POSITION_ACTION_QUEUE_WIDGET_ID,
                        "payload": {"x": idx % 4, "y": idx % 3},
                    }
                ]
            },
        )
        assert patch.status_code == 200, patch.text
        etag = patch.headers["etag"]

    versions_resp = client.get(f"{WS}/{desk_id}/versions", headers=headers)
    assert versions_resp.status_code == 200
    versions = versions_resp.json()["data"]
    assert len(versions) == cap
    assert len(store._workspace_versions[desk_id]) == cap

    # Dashboard versions start at 2 for first desk PATCH -> last is total_mutations + 1
    expected_dash_versions = list(range(total_mutations + 1 - cap + 1, total_mutations + 2))
    assert [v["dashboardVersion"] for v in versions] == expected_dash_versions
    assert versions[-1]["status"] == "active"
    assert all(v["status"] == "superseded" for v in versions[:-1])

    # Verify cap also bounds strategy workspace versions
    clock.iso = "2026-06-26T10:00:00Z"
    strat = make_workspace(client, strategy="strat-cap")
    strat_id = strat["workspace"]["id"]
    strat_etag = strat["etag"]
    strat_wid = strat["workspace"]["views"][0]["widgets"][0]["id"]
    for idx in range(cap + 2):
        clock.iso = f"2026-06-{27 + (idx // 15):02d}T10:00:00Z"
        patch = client.patch(
            f"{WS}/{strat_id}/layout",
            headers=_tenant_headers("t1", "u1", **{"Idempotency-Key": idem(), "If-Match": strat_etag}),
            json={
                "operations": [
                    {"kind": "move_widget", "widgetId": strat_wid, "payload": {"x": idx % 3, "y": idx % 2}}
                ]
            },
        )
        assert patch.status_code == 200, patch.text
        strat_etag = patch.headers["etag"]

    assert len(store.list_workspace_version_records(strat_id, tenant_id="t1", user_id="u1")) == cap


# ---------------------------------------------------------------------------
# AC6: Rollback safety — pre-change readers on a store containing a desk record
# ---------------------------------------------------------------------------


def test_rollback_safety_pre_change_readers_ignore_persisted_desk_record_for_strategy_reads():
    store = TradingRoomStore()
    clock = Clock()
    client = _make_multi_tenant_app(store, clock)

    # 1. Persist a desk workspace via PATCH /layout
    desk_resp = client.get(f"{WS}/lookup", headers=_tenant_headers("t1", "u1"))
    desk_id = desk_resp.json()["data"]["id"]
    desk_save = client.patch(
        f"{WS}/{desk_id}/layout",
        headers=_tenant_headers(
            "t1", "u1", **{"Idempotency-Key": idem(), "If-Match": desk_resp.headers["etag"]}
        ),
        json={
            "operations": [
                {"kind": "move_widget", "widgetId": DESK_POSITION_ACTION_QUEUE_WIDGET_ID, "payload": {"x": 2, "y": 0}}
            ]
        },
    )
    assert desk_save.status_code == 200

    # 2. Persist a real strategy workspace in the same store
    strat_ws = make_workspace(client, strategy="strat-rollback")["workspace"]
    strat_ws_id = strat_ws["id"]

    # 3. Round-trip the exact PostgresTradingRoomStore JSONB payload (_STATE_ATTRS)
    serialized = json.dumps(
        {attr: getattr(store, attr) for attr in PostgresTradingRoomStore._STATE_ATTRS}
    )
    reloaded_payload = json.loads(serialized)

    # Load into a fresh store as PostgresTradingRoomStore._load_into does on boot/rollback
    restored = TradingRoomStore()
    for attr in PostgresTradingRoomStore._STATE_ATTRS:
        setattr(restored, attr, copy.deepcopy(reloaded_payload.get(attr, {})))

    # 4. Pre-change reader logic: strategy lookup ignores desk record, lists & versions succeed cleanly
    def pre_change_list_workspaces(
        raw_workspaces: Dict[str, Dict[str, Any]],
        *,
        tenant_id: str,
        user_id: str,
        strategy_id: str | None = None,
    ) -> list[Dict[str, Any]]:
        results = []
        for record in raw_workspaces.values():
            if str(record.get("tenant_id") or "") != tenant_id or str(record.get("user_id") or "") != user_id:
                continue
            ws = record.get("workspace") or {}
            ws_strategy_id = str(ws.get("strategyId") or ws.get("strategy_id") or "")
            if strategy_id and ws_strategy_id != strategy_id:
                continue
            results.append(copy.deepcopy(ws))
        results.sort(key=lambda item: str(item.get("updatedAt") or item.get("createdAt") or ""), reverse=True)
        return results

    strat_only = pre_change_list_workspaces(
        restored._workspaces, tenant_id="t1", user_id="u1", strategy_id="strat-rollback"
    )
    assert [w["id"] for w in strat_only] == [strat_ws_id]

    all_listed = pre_change_list_workspaces(restored._workspaces, tenant_id="t1", user_id="u1")
    assert {w["id"] for w in all_listed} == {desk_id, strat_ws_id}
    for ws in all_listed:
        _normalize_views_legacy_data_availability(ws.get("views") or [])
        assert _workspace_etag(ws).startswith('"tr-workspace:')

    # Current store readers also serve strategy workspaces and proposals cleanly alongside desk record
    assert restored.get_workspace_for_strategy("strat-rollback", tenant_id="t1", user_id="u1")["id"] == strat_ws_id
    assert len(restored.list_workspace_version_records(strat_ws_id, tenant_id="t1", user_id="u1")) == 1
    assert len(restored.list_workspace_version_records(desk_id, tenant_id="t1", user_id="u1")) == 1
    revs = restored.list_workspace_revision_proposals(
        tenant_id="t1", user_id="u1", workspace_id=strat_ws_id, strategy_id="strat-rollback"
    )
    assert revs["workspace_id"] == strat_ws_id
