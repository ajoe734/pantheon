"""Governed Library entitlement: derived from verified identity claims, fail-closed, never allow-all."""
from __future__ import annotations

import copy
import json

import pytest

from ..router import make_fail_closed_entitlement_fn  # noqa: F401  (agora.router)
from .library_entitlement import claimed_data_sources, make_governed_library_entitlement_provider


def test_claims_grant_only_declared_sources_and_ignore_wildcard():
    ident = {"user_id": "u", "tenant_id": "t", "claims": {
        "scope": "agora:data:market_ohlcv agora:data:*", "data_sources": ["paper_book", "bad!id"]}}
    assert claimed_data_sources(ident) == {"market_ohlcv", "paper_book"}
    assert claimed_data_sources({"user_id": "u"}) == frozenset()


def test_provider_positive_negative_and_fail_closed():
    prov = make_governed_library_entitlement_provider(lambda: {"market_ohlcv", "paper_book"})
    fn = make_fail_closed_entitlement_fn(prov)
    assert fn("t", "u", claimed_sources={"market_ohlcv", "secret_src"}) == {"market_ohlcv"}  # positive + unknown denied
    assert fn("t", "u") == set()  # unclaimed => deny
    assert fn("", "u", claimed_sources={"market_ohlcv"}) == set()

    def boom():
        raise RuntimeError("registry down")
    assert make_fail_closed_entitlement_fn(make_governed_library_entitlement_provider(boom))(
        "t", "u", claimed_sources={"market_ohlcv"}) == set()
    assert make_fail_closed_entitlement_fn(None)("t", "u", claimed_sources={"x"}) == set()


def test_workspace_route_translates_receipt_413_429(monkeypatch):
    import pytest
    from .library_models import LibraryError, quota_error
    from .library_test_support import Clock, h, idem, make_app
    from .store import TradingRoomStore

    for exc, status in ((quota_error("library_quota_reached", "q"), 429),
                        (LibraryError(413, "REQUEST_TOO_LARGE", "idempotency_response_too_large", "big"), 413)):
        store = TradingRoomStore()
        client = make_app(store, Clock())
        orig = store._record_receipt

        def boom(*a, _exc=exc, **k):
            raise _exc
        monkeypatch.setattr(store, "_record_receipt", boom)
        r = client.post("/bff/agora/strategies/strat-wb/trading-room/proposals",
                        headers=h("u1", "t1", **{"Idempotency-Key": idem()}), json={"strategyVersion": "V4"})
        assert r.status_code == status, r.text
        monkeypatch.setattr(store, "_record_receipt", orig)


def test_user_retained_payload_bytes_counts_idempotency_receipts():
    from .library_models import IdempotencyContext
    from .store import TradingRoomStore

    store = TradingRoomStore()
    before = store.user_retained_payload_bytes("t1", "u1")
    ctx = IdempotencyContext("library.test", "res", "k1", "sha")
    store.record_idempotency_receipt("t1", "u1", ctx, status=200, etag=None,
                                     body={"x": "y" * 2000}, ref={}, now="2026-06-22T10:00:00Z")
    after = store.user_retained_payload_bytes("t1", "u1")
    assert after - before >= 2000
    assert store.user_retained_payload_bytes("t1", "u2") == 0


def test_dependency_lock_populates_plugins_vega_and_factor_rules():
    import pytest
    from .library_models import LibraryError
    from .library_service import LibraryService

    svc = LibraryService.__new__(LibraryService)
    digest = "a" * 64
    widgets = [
        {"widgetType": "factor_series", "id": "w1", "query": {"rule_ref": "r1", "rule_digest": digest},
         "rendererAdapter": "vega_lite",
         "dependencyPins": {"vega": {"vega_lite": "5.21.0", "vega": "5.30.0", "vega_interpreter": "1.0.0"}}},
        {"widgetType": "plug", "id": "w2", "query": {}, "plugin": {
            "plugin_id": "p", "plugin_version": "1.2.3", "artifact_digest": "sha256:" + "b" * 64,
            "host_api_version": "1.0.0"}},
    ]
    assert svc._factor_rule_pins(widgets)[0]["rule_digest"] == digest
    assert svc._vega_runtime(widgets)["adapter_contract_version"] == "1.0.0"
    assert svc._plugin_pins(widgets, {})[0]["plugin_version"] == "1.2.3"
    assert svc._vega_runtime([{"widgetType": "x", "query": {}}]) is None
    with pytest.raises(LibraryError):
        svc._vega_runtime([{"rendererAdapter": "vega_lite"}])
    with pytest.raises(LibraryError):
        svc._factor_rule_pins([{"query": {"rule_ref": "r", "rule_digest": "latest"}}])


def test_vega_runtime_rejects_unpinned_versions():
    import pytest
    from .library_models import LibraryError
    from .library_service import LibraryService

    svc = LibraryService.__new__(LibraryService)
    for bad in ("latest", "^5.30.0", "*"):
        for key in ("vega_lite", "vega", "vega_interpreter"):
            pins = {"vega_lite": "5.21.0", "vega": "5.30.0", "vega_interpreter": "1.0.0", key: bad}
            with pytest.raises(LibraryError):
                svc._vega_runtime([{"rendererAdapter": "vega_lite", "dependencyPins": {"vega": pins}}])
    with pytest.raises(LibraryError):
        svc._assert_pinned({"registry": {"registry_version": "widget_registry.v3"},
                            "vega_runtime": {"adapter_contract_version": "^1.0.0",
                                             "release_build_manifest_ref": "vega-lite@5.21.0+vega@5.30.0"}})


def test_replay_snapshot_missing_translates_to_409_not_500():
    from .library_models import LibraryError
    err = LibraryError(409, "RESOURCE_CONFLICT", "library_replay_snapshot_missing", "missing")
    assert err.status == 409
    import inspect
    from .routes import library as routes_library
    assert "guard(lambda: library.workspace_for_receipt" in inspect.getsource(routes_library)


def test_library_known_sources_cover_all_registry_releases():
    import inspect
    from ...core import app_factory
    src = inspect.getsource(app_factory)
    assert "for version in REGISTRY_RELEASE_FILES" in src
    from ..widget_registry import REGISTRY_RELEASE_FILES, load_registry
    union = set()
    for v in REGISTRY_RELEASE_FILES:
        entries, _ = load_registry(v)
        union.update(s for e in entries.values() for s in (e.get("allowed_data_sources") or []))
    assert "agora.factor.series" in union


# --------------------------------------------------------------------------------------------------
# Registry v4: Library vega_lite / approved plugin admission, immutability, /bff/version identity
# --------------------------------------------------------------------------------------------------

_LIB = "/bff/agora/library"
_V4 = "widget_registry.v4"
_VEGA_PINS = {"vega_lite": "6.5.0", "vega": "6.4.0", "vega_interpreter": "2.3.2"}
_PLUGIN_ID = "candidate-funnel-bars"
_LEGACY_DIGESTS = {
    "1.0.0": "sha256:ddf23df16870634563a922d3fad0a33012ef32cc0b2a330e05d12b3d701e069d",
    "1.1.0": "sha256:f474cdac54732f94ebd8607cf9bbf0502502415c9320246323f207f0904c714f",
}

# execute-plans #1247, evidence blob 23827805445cf0c1b5796df17444704aeacae428.
_PLUGIN_DIGESTS = {
    **_LEGACY_DIGESTS,
    "1.2.0": "sha256:0fc949f7f1b312367af0b0a7d4674c0309855ddf940e11b48357a89fd828dd45",
}
_ENTRY_120 = "assets/candidateFunnelBars.1.2.0-BDrYeT-0.js"
_ARTIFACT_120 = {
    "manifest_version": "1.0", "plugin_id": _PLUGIN_ID, "plugin_version": "1.2.0", "host_api_version": "1.0.0",
    "source_digest": "sha256:dc8f569bb91b35f7c43e40cd19f8bd0e27f979acf6ce5122a2a85b9eca961381",
    "build_recipe_digest": "sha256:0357f067df60e6d0a7c926f325369f6715eb86d77bbdfa0be5079414190e3fcb",
    "entry": _ENTRY_120,
    "files": [{"path": _ENTRY_120, "kind": "js", "bytes": 1566,
               "sha256": "69af1d24f00afbd59e526a35c760384ea39c91b1f1f8a6c45714917afa8ca8e6"}],
}


def _checksum(version):
    from ..widget_registry import load_registry
    return load_registry(version)[1]


def _common(widget_id, widget_type, source, chart, interactions):
    return {
        "id": widget_id, "widgetType": widget_type, "title": widget_id, "purpose": "proof",
        "whyIncluded": "proof", "dataSource": source,
        "query": {"filters": {"strategy_id": "strat-1"}, "sort": {}, "limit": 200, "window": "20d"},
        "chartSpec": chart, "interactions": interactions,
        "placement": {"x": 0, "y": 0, "width": 4, "height": 3, "minWidth": 3, "minHeight": 2, "maxWidth": 12, "maxHeight": 8},
        "minSize": {"width": 3, "height": 2}, "maxSize": {"width": 12, "height": 8},
        "sensitivity": "user_private", "visible": True,
    }


def _vega_chart():
    return {
        "spec_version": "2.1",
        "chart": {"node_type": "layer", "node_id": "flow_layer", "children": [
            {"node_type": "leaf", "node_id": "price_line", "kind": "line", "encodings": {
                "x": {"field": "trade_date", "type": "temporal"}, "y": {"field": "close", "type": "quantitative"}}},
            {"node_type": "leaf", "node_id": "flow_area", "kind": "area", "encodings": {
                "x": {"field": "trade_date", "type": "temporal"}, "y": {"field": "cumulative_net_value", "type": "quantitative"}}},
        ]},
        "selections": [{"selection_id": "brush", "type": "interval", "fields": ["trade_date"], "encodings": ["x"],
                        "resolve": "global", "group_id": "desk_sync"}],
        "interactions": [{"kind": "request_widget_revision"}],
    }


def _vega_widget(*, version=_V4, **override):
    widget = _common("v4_vega_overlay", "branch_flow_price_overlay", "winner_branch.branch_flow_daily", _vega_chart(),
                     [{"kind": "request_widget_revision"}])
    pins = {"registry": {"version": version, "checksum": _checksum(version)}, "vega": dict(_VEGA_PINS)}
    widget.update(rendererAdapter="vega_lite", renderer_adapter="vega_lite", registryVersion=version,
                  registry_version=version, registryChecksum=_checksum(version), dependency_pins=pins)
    widget.update(override)
    return widget


def _factor_widget():
    chart = {"spec_version": "2.1", "chart": {"node_type": "leaf", "node_id": "series", "kind": "line", "encodings": {
        "x": {"field": "timestamp", "type": "temporal"}, "y": {"field": "value", "type": "quantitative"}}}}
    widget = _common("v4_factor_series", "factor_series", "agora.factor.series", chart, [{"kind": "request_widget_revision"}])
    widget["query"] = {"rule_ref": "factor_momentum_20d", "rule_digest": "7" * 64, "dataset_ref": "tw_price_daily"}
    widget.update(rendererAdapter="vega_lite", registryVersion=_V4, registryChecksum=_checksum(_V4),
                  dependencyPins={"registry": {"version": _V4, "checksum": _checksum(_V4)}, "vega": dict(_VEGA_PINS)})
    return widget


def _plugin_pin(version="1.1.0", **override):
    pin = {"plugin_id": _PLUGIN_ID, "plugin_version": version, "artifact_digest": _PLUGIN_DIGESTS[version],
           "host_api_version": "1.0.0"}
    pin.update(override)
    return pin


def _plugin_widget(version="1.1.0", *, registry=_V4, plugin_override=None, **override):
    chart = {"spec_version": "1.0", "kind": "sankey", "encodings": {
        "source": {"field": "source", "type": "nominal"}, "target": {"field": "target", "type": "nominal"},
        "value": {"field": "flow", "type": "quantitative"}}, "transforms": [], "tooltip_fields": [],
        "thresholds": [], "click_action": {"kind": "request_widget_revision"}, "options": {}}
    widget = _common("v4_candidate_funnel", "candidate_funnel", "agora.candidate.members", chart,
                     [{"kind": "filter_workspace"}, {"kind": "open_candidate"}, {"kind": "request_widget_revision"}])
    pin = _plugin_pin(version, **(plugin_override or {}))
    widget.update(renderMode="plugin", registryVersion=registry, registryChecksum=_checksum(registry),
                  plugin={**pin, "config": {}},
                  dependencyPins={"registry": {"version": registry, "checksum": _checksum(registry)}, "plugin": pin})
    widget.update(override)
    return widget


def _client():
    from .library_test_support import Clock, make_app
    from .store import TradingRoomStore
    return make_app(TradingRoomStore(), Clock())


def _create(client, payload, kind="widget"):
    from .library_test_support import h, idem
    return client.post(f"{_LIB}/assets", headers=h(**{"Idempotency-Key": idem()}),
                       json={"assetKind": kind, "title": "v4 proof", "payload": payload})


def _publish(client, created):
    from .library_test_support import h, idem
    asset_id = created.json()["data"]["asset"]["assetId"]
    pre = client.post(f"{_LIB}/assets/{asset_id}/publish-preview", headers=h(), json={"targetVisibility": "tenant_published"})
    assert pre.status_code == 200, pre.text
    data = pre.json()["data"]
    return client.post(f"{_LIB}/assets/{asset_id}/releases",
                       headers=h(**{"Idempotency-Key": idem(), "If-Match": created.headers["etag"]}),
                       json={"targetVisibility": "tenant_published", "confirmationToken": data["confirmationToken"],
                             "previewDigest": data["previewDigest"]})


def test_v4_registry_is_immutable_successor_with_approved_plugin():
    import hashlib
    import json
    from ..widget_registry import REGISTRY_RELEASE_FILES, _SPECS_DIR, check_registry_drift, load_registry

    pinned = {
        _V4: "6ade78cd9a073ab390d416fe9fe412c62ff03fbe35773417cf8314cf362861bc",
        "widget_registry.v1": "add7f379f4ff1f3c0c0930a566a269897cd497fb22ef53bbdfecb2b1d85c34d4",
        "widget_registry.v2": "b0fc1962165f85580ad9115f9177dc1c524e1e3436674ac48f3d12f9d2b06225",
        "widget_registry.v3": "54c230d014705382632182bbec96571fa4165588c9cf82089a18941d46502e2f",
    }
    for version, sha in pinned.items():
        with open(REGISTRY_RELEASE_FILES[version], "rb") as fh:
            assert hashlib.sha256(fh.read()).hexdigest() == sha, version
    v3, _ = load_registry("widget_registry.v3")
    v4, checksum = load_registry(_V4)
    assert len(v4) == 43 and set(v4) == set(v3)
    assert {k for k in v4 if v4[k] != v3[k]} == {"candidate_funnel"}
    funnel = v4["candidate_funnel"]
    assert funnel["allowed_renderer_adapters"] == ["echarts", "plugin"] and funnel["renderer"] == "plugin"
    plugin = funnel["plugin"]
    assert (plugin["plugin_id"], plugin["host_api_version"]) == (_PLUGIN_ID, "1.0.0")
    assert {v["plugin_version"]: v["artifact_digest"] for v in plugin["approved_versions"]} == _LEGACY_DIGESTS
    with open(f"{_SPECS_DIR}/widget_registry.release.json") as fh:
        releases = {r["registry_version"]: r for r in json.load(fh)["releases"]}
    assert releases[_V4]["state"] == "active" and releases[_V4]["sha256"] == checksum
    assert check_registry_drift() == []


def test_vega_lite_widget_saves_and_publishes_with_explicit_v4_pin():
    client = _client()
    created = _create(client, _vega_widget())
    assert created.status_code == 201, created.text
    release = _publish(client, created)
    assert release.status_code == 201, release.text
    lock = release.json()["data"]["release"]["dependencyLock"]
    assert lock["registry"] == {"registry_version": _V4, "registry_checksum": _checksum(_V4)}
    assert lock["vega_runtime"]["release_build_manifest_ref"] == "vega-lite@6.5.0+vega@6.4.0"


def test_vega_lite_resolves_v4_without_pin_and_keeps_v3_pin_compatible():
    client = _client()
    bare = _vega_widget()
    for key in ("registryVersion", "registry_version", "registryChecksum", "registry_checksum"):
        bare.pop(key, None)
    bare["dependency_pins"] = {"vega": dict(_VEGA_PINS)}
    inferred = _publish(client, _create(client, bare))
    assert inferred.json()["data"]["release"]["dependencyLock"]["registry"]["registry_version"] == _V4
    v3 = _vega_widget(version="widget_registry.v3")
    published = _publish(client, _create(client, v3))
    assert published.status_code == 201, published.text
    assert published.json()["data"]["release"]["dependencyLock"]["registry"]["registry_version"] == "widget_registry.v3"


def test_factor_series_vega_widget_saves_and_publishes():
    client = _client()
    created = _create(client, _factor_widget())
    assert created.status_code == 201, created.text
    release = _publish(client, created)
    assert release.status_code == 201, release.text
    assert release.json()["data"]["release"]["dependencyLock"]["factor_rules"][0]["rule_ref"] == "factor_momentum_20d"


def test_plugin_widget_saves_and_publishes_for_each_approved_version():
    client = _client()
    for version in ("1.1.0", "1.0.0"):
        created = _create(client, _plugin_widget(version))
        assert created.status_code == 201, created.text
        release = _publish(client, created)
        assert release.status_code == 201, release.text
        lock = release.json()["data"]["release"]["dependencyLock"]
        assert lock["registry"]["registry_version"] == _V4
        assert lock["plugins"] == [{"widget_type": "candidate_funnel", **_plugin_pin(version)}]


def test_workspace_template_with_vega_and_plugin_widgets_publishes_on_v4():
    client = _client()
    view = {"id": "v4_view", "title": "v4", "purpose": "proof", "order": 1, "layoutTemplate": "grid",
            "widgets": [_vega_widget(), _plugin_widget()], "widgetCount": 2}
    created = _create(client, {"views": [view]}, kind="workspace_template")
    assert created.status_code == 201, created.text
    release = _publish(client, created)
    assert release.status_code == 201, release.text
    lock = release.json()["data"]["release"]["dependencyLock"]
    assert lock["registry"]["registry_version"] == _V4 and lock["plugins"] and lock["vega_runtime"]


def _reason(response):
    detail = response.json()["detail"]
    return detail.get("reason"), detail.get("message", "")


def test_unapproved_plugins_are_rejected():
    client = _client()
    for override in ({"plugin_id": "rogue-bars"}, {"artifact_digest": "sha256:" + "0" * 64},
                     {"host_api_version": "2.0.0"}):
        r = _create(client, _plugin_widget(plugin_override=override))
        assert r.status_code == 422 and _reason(r)[0] == "library_schema_or_registry_incompatible", (override, r.text)
    unapproved = _plugin_widget()
    unapproved["plugin"].update(plugin_version="1.2.0")
    unapproved["dependencyPins"]["plugin"]["plugin_version"] = "1.2.0"
    assert _create(client, unapproved).status_code == 422
    configured = _plugin_widget()
    configured["plugin"]["config"] = {"remote_url": "x"}
    assert _create(client, configured).status_code == 422
    wrong_widget = _factor_widget()
    wrong_widget.pop("rendererAdapter")
    wrong_widget["plugin"] = {**_plugin_pin(), "config": {}}
    assert _create(client, wrong_widget).status_code == 422
    mismatch = _plugin_widget()
    mismatch["dependencyPins"]["plugin"]["artifact_digest"] = _PLUGIN_DIGESTS["1.0.0"]
    assert _create(client, mismatch).status_code == 422
    on_v3 = _plugin_widget(registryVersion="widget_registry.v3", registryChecksum=_checksum("widget_registry.v3"))
    on_v3["dependencyPins"]["registry"] = {"version": "widget_registry.v3", "checksum": _checksum("widget_registry.v3")}
    assert _create(client, on_v3).status_code == 422
    adapter_only = _plugin_widget()
    adapter_only.pop("plugin")
    adapter_only.pop("dependencyPins")
    assert _create(client, adapter_only).status_code == 422


def test_unpinned_vega_dependencies_are_rejected():
    client = _client()
    no_pins = _vega_widget()
    no_pins["dependency_pins"].pop("vega")
    r = _create(client, no_pins)
    assert r.status_code == 422 and _reason(r)[0] == "library_unpinned_dependency_rejected", r.text
    for bad in ("latest", "^6.5.0", "6", "~6.5.0"):
        widget = _vega_widget()
        widget["dependency_pins"]["vega"]["vega_lite"] = bad
        r = _create(client, widget)
        assert r.status_code == 422 and _reason(r)[0] == "library_unpinned_dependency_rejected", (bad, r.text)
    partial = _vega_widget()
    partial["dependency_pins"]["vega"].pop("vega_interpreter")
    assert _create(client, partial).status_code == 422
    on_echarts = _vega_widget(rendererAdapter="echarts", renderer_adapter="echarts")
    assert _create(client, on_echarts).status_code == 422


def test_registry_pin_conflicts_and_checksum_mismatch_fail_closed():
    client = _client()
    wrong = "sha256:" + "0" * 64
    for override in ({"registryChecksum": wrong, "registry_checksum": wrong}, {"registryVersion": "widget_registry.v3"},
                     {"registryVersion": "widget_registry.v9", "registry_version": "widget_registry.v9"},
                     {"rendererAdapter": "echarts"}):
        r = _create(client, _vega_widget(**override))
        assert r.status_code == 422 and _reason(r)[0] == "library_schema_or_registry_incompatible", (override, r.text)
    pins_wrong = _vega_widget()
    pins_wrong["dependency_pins"]["registry"]["checksum"] = wrong
    assert _create(client, pins_wrong).status_code == 422
    view = {"id": "v", "title": "v", "purpose": "p", "order": 1, "layoutTemplate": "grid", "widgetCount": 2,
            "widgets": [_vega_widget(), _vega_widget(version="widget_registry.v3", id="other")]}
    assert _create(client, {"views": [view]}, kind="workspace_template").status_code == 422


def test_plain_widgets_keep_default_registry_and_vega_specs_stay_out_of_v2():
    from ..widget_registry import DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS, load_registry
    from .library_test_support import make_workspace, sample_widget
    assert DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS == "widget_registry.v2"
    client = _client()
    ws = make_workspace(client)
    created = _create(client, sample_widget(ws["workspace"]))
    assert created.status_code == 201, created.text
    lock = _publish(client, created).json()["data"]["release"]["dependencyLock"]
    assert lock["registry"]["registry_version"] == "widget_registry.v2"
    v2_entries, _ = load_registry("widget_registry.v2")
    assert "vega_lite" in v2_entries["branch_flow_price_overlay"]["allowed_renderer_adapters"]
    # an explicit v2 pin stays honoured (v2 immutability), never silently upgraded to v4
    pinned_v2 = _create(client, _vega_widget(version="widget_registry.v2"))
    assert pinned_v2.status_code == 201, pinned_v2.text
    assert _publish(client, pinned_v2).json()["data"]["release"]["dependencyLock"]["registry"][
        "registry_version"] == "widget_registry.v2"


def test_bff_version_publishes_registry_release_matching_manifest():
    import json
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from ...core.app_factory import create_core_router, create_version_handler, sem_bff_version_default
    from ..widget_registry import _RELEASE_MANIFEST_PATH

    with open(_RELEASE_MANIFEST_PATH) as fh:
        latest = [r for r in json.load(fh)["releases"] if r["state"] == "active"][-1]
    for handler in (sem_bff_version_default, create_version_handler(source_commit_fn=lambda: "a" * 40)):
        app = FastAPI()
        app.include_router(create_core_router({"sem_bff_version": handler}))
        body = TestClient(app).get("/bff/version").json()
        assert body["registry_release"] == latest["registry_version"] == _V4
        assert body["registry_release_sha256"] == latest["sha256"] == _checksum(_V4)
        assert body["service"] == "operator-bff" and body["version"] == "0.2.0"


def test_v4_plugin_and_vega_widgets_install_into_a_workspace_and_revalidate():
    from .library_test_support import h, idem, make_workspace
    client = _client()
    ws = make_workspace(client)
    for payload in (_plugin_widget(), _vega_widget()):
        release = _publish(client, _create(client, payload))
        assert release.status_code == 201, release.text
        release_id = release.json()["data"]["release"]["releaseId"]
        preview = client.post(f"{_LIB}/installations/preview", headers=h(**{"Idempotency-Key": idem()}),
                              json={"releaseId": release_id, "workspaceId": ws["workspace"]["id"]})
        assert preview.status_code == 201, preview.text
        assert preview.json()["data"]["canActivate"] is True
        applied = client.post(f"{_LIB}/installations/apply",
                              headers=h(**{"Idempotency-Key": idem(), "If-Match": ws["etag"]}),
                              json={"previewId": preview.json()["data"]["previewId"]})
        assert applied.status_code == 200, applied.text
        data = applied.json()["data"]
        installed = [w for v in data["workspace"]["views"] for w in v["widgets"] if w["id"].startswith(payload["id"])]
        assert len(installed) == 1 and installed[0]["registryVersion"] == _V4
        ws = {"workspace": data["workspace"], "etag": applied.headers["etag"]}


def test_dev_login_jwt_grants_governed_library_sources(monkeypatch, tmp_path):
    """Dev-login JWT -> verified identity -> claimed_data_sources -> governed provider, against the real registry."""
    import asyncio
    import os

    from ...auth.handlers import bff_auth_dev_login
    from ...auth.policy import create_auth_dependencies, extract_identity_jwt
    from ...session_lifecycle_store import SessionLifecycleStore
    from ..widget_registry import REGISTRY_RELEASE_FILES, load_registry

    for key in list(os.environ):
        if key.startswith("PANTHEON_BFF_"):
            monkeypatch.delenv(key)
    monkeypatch.delenv("PANTHEON_ENV", raising=False)
    monkeypatch.delenv("PANTHEON_DEPLOYMENT_STAGE", raising=False)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", "synthetic-test-key-32-chars-long-xxx")
    monkeypatch.setenv("PANTHEON_BFF_JWT_ISSUER", "synthetic-test-issuer")
    monkeypatch.setenv("PANTHEON_BFF_JWT_AUDIENCE", "bff-operators")
    for name in ("OPERATOR_B", "VIEWER"):
        monkeypatch.setenv(f"PANTHEON_BFF_DEV_LOGIN_{name}_CLIENT_ID", f"client-{name}")
        monkeypatch.setenv(f"PANTHEON_BFF_DEV_LOGIN_{name}_CLIENT_SECRET", f"synthetic-{name}")

    known = {s for v in REGISTRY_RELEASE_FILES for e in load_registry(v)[0].values()
             for s in (e.get("allowed_data_sources") or [])}
    assert "options.greeks" in known  # denial below must come from the missing claim, not an unknown source
    provider = make_fail_closed_entitlement_fn(make_governed_library_entitlement_provider(lambda: known))
    deps = create_auth_dependencies(session_lifecycle_store=SessionLifecycleStore(str(tmp_path / "sessions.json")))

    def allowed(name):
        issued = asyncio.run(bff_auth_dev_login(
            payload={"client_id": f"client-{name}", "client_secret": f"synthetic-{name}"}, deps=deps))
        identity = extract_identity_jwt(f"Bearer {issued['access_token']}")
        claimed = claimed_data_sources(identity)
        return provider("tenant-dev", identity.operator_id, claimed_sources=claimed)

    operator = allowed("OPERATOR_B")
    assert {"agora.candidate.members", "winner_branch.branch_flow_daily"} <= operator
    assert "options.greeks" not in operator
    assert allowed("VIEWER") == set()


# --------------------------------------------------------------------------------------------------
# WidgetSpec 2.2 / ChartSpec 2.1 preserved through Library save -> publish -> install -> reload
# --------------------------------------------------------------------------------------------------

def _widget22(version=_V4, **override):
    widget = _vega_widget(version=version)
    widget["chartSpec"]["interactions"] = [{"kind": "request_widget_revision"}]
    widget.update(specVersion="2.2", spec_version="2.2", renderMode="chart_spec", render_mode="chart_spec", query={"strategy_id": "strat-1", "limit": 200})
    widget.update(override)
    return widget


def test_widget22_chart21_survives_publish_install_and_reload():
    from .library_test_support import h, idem, make_workspace
    client = _client()
    ws = make_workspace(client)
    payload = _widget22()
    payload["chartSpec"]["interactions"][0]["params"] = {"note": "first"}
    created = _create(client, payload)
    assert created.status_code == 201, created.text
    release = _publish(client, created)
    assert release.status_code == 201, release.text
    lock = release.json()["data"]["release"]["dependencyLock"]
    assert lock["registry"] == {"registry_version": _V4, "registry_checksum": _checksum(_V4)}
    assert lock["widget_definitions"][0]["widget_spec_version"] == "2.2"
    assert lock["widget_definitions"][0]["chart_spec_version"] == "2.1"
    release_id = release.json()["data"]["release"]["releaseId"]
    preview = client.post(f"{_LIB}/installations/preview", headers=h(**{"Idempotency-Key": idem()}),
                          json={"releaseId": release_id, "workspaceId": ws["workspace"]["id"]})
    assert preview.status_code == 201, preview.text
    applied = client.post(f"{_LIB}/installations/apply",
                          headers=h(**{"Idempotency-Key": idem(), "If-Match": ws["etag"]}),
                          json={"previewId": preview.json()["data"]["previewId"]})
    assert applied.status_code == 200, applied.text
    wid = ws["workspace"]["id"]

    def check_workspace(workspace, expected):
        installed = [w for v in workspace["views"] for w in v["widgets"] if w["id"].startswith(payload["id"])]
        assert len(installed) == 1
        got = installed[0]
        assert got["specVersion"] == "2.2" and got["registryVersion"] == _V4
        assert got["chartSpec"] == expected["chartSpec"]
        assert got["dependency_pins"] == expected["dependency_pins"]
        assert got["query"] == payload["query"]

    def check_install(response, expected, expected_lock):
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["installation"]["dependencyLock"] == expected_lock
        check_workspace(data["workspace"], expected)
        reloaded = client.get(f"/bff/agora/trading-room/workspaces/{wid}", headers=h())
        assert reloaded.status_code == 200, reloaded.text
        check_workspace(reloaded.json()["data"], expected)

    check_install(applied, payload, lock)
    updated = copy.deepcopy(payload)
    updated["chartSpec"]["interactions"][0]["params"]["note"] = "second"
    url = f"{_LIB}/assets/{created.json()['data']['asset']['assetId']}"
    etag = client.get(url, headers=h()).headers["etag"]
    patch = client.patch(url, headers=h(**{"Idempotency-Key": idem(), "If-Match": etag}), json={"payload": updated})
    assert patch.status_code == 200, patch.text
    second = _publish(client, patch)
    assert second.status_code == 201, second.text
    upgraded = _change_install(client, applied, "upgrade")
    check_install(upgraded, updated, second.json()["data"]["release"]["dependencyLock"])
    check_install(_change_install(client, upgraded, "rollback"), payload, lock)


def test_widget22_negative_controls_are_refused_and_legacy_lock_unchanged():
    client = _client()
    wrong = "sha256:" + "0" * 64
    for override in ({"specVersion": "2.5", "spec_version": "2.5"},
                     {"specVersion": "latest", "spec_version": "latest"},
                     {"specVersion": "2.2", "spec_version": "2.1"},  # contradictory aliases
                     {"registryVersion": "latest", "registry_version": "latest"},
                     {"registryChecksum": wrong, "registry_checksum": wrong},
                     {"query": {"filters": {}, "limit": 10}},  # 2.0 query shape under 2.2
                     {"rendererAdapter": "unknown_renderer", "renderer_adapter": "unknown_renderer"}):
        r = _create(client, _widget22(**override))
        assert r.status_code == 422, (override, r.text)
        assert "render_mode" not in r.text, (override, r.text)  # refused for the intended reason
    old_chart = _widget22()
    old_chart["chartSpec"]["spec_version"] = "2.0"  # ChartSpec 2.0 inside WidgetSpec 2.2
    assert _create(client, old_chart).status_code == 422
    # legacy (undeclared spec_version) vega widget keeps its 2.0 projection and publishes unchanged
    legacy = _publish(client, _create(client, _vega_widget()))
    assert legacy.status_code == 201, legacy.text
    definition = legacy.json()["data"]["release"]["dependencyLock"]["widget_definitions"][0]
    assert definition["widget_spec_version"] == "2.0" and definition["chart_spec_version"] == "2.1"


def test_unsupported_explicit_chart_spec_version_refused_before_lock():
    client = _client()
    for bad in ("latest", "*", "9.9"):
        plain = _vega_widget()  # legacy shape: no WidgetSpec runtime fields at all
        for field in ("rendererAdapter", "renderer_adapter", "dependency_pins", "registryVersion",
                      "registry_version", "registryChecksum"):
            plain.pop(field)
        for payload in (plain, _vega_widget(), _widget22()):
            payload["chartSpec"]["spec_version"] = bad
            r = _create(client, payload)
            assert r.status_code == 422, (bad, r.text)


_FACTOR_QUERY = {"rule_ref": "factor_momentum_20d", "rule_digest": "7" * 64, "dataset_ref": "tw_price_daily",
                 "evaluator_semantics_version": "factor_rule_eval.v2", "instrument": "2330", "frequency": "1d",
                 "window": {"start": "2026-01-01T00:00:00Z", "end": "2026-02-01T00:00:00Z"}}


def _conflicting_chart_payloads():
    plain = _vega_widget()  # legacy shape: no WidgetSpec runtime fields at all
    for field in ("rendererAdapter", "renderer_adapter", "dependency_pins", "registryVersion",
                  "registry_version", "registryChecksum"):
        plain.pop(field)
    for chart_patch in ({"version": "2.0"}, {"adapter": "bogus"}, {"spec_version": ["2.1"]},
                        {"spec_version": {"a": 1}}):
        for base in (_vega_widget, _widget22):
            payload = copy.deepcopy(plain) if base is _vega_widget and chart_patch.get("version") else base()
            payload["chartSpec"].update(chart_patch)
            yield chart_patch, payload
    echarts = _vega_widget(rendererAdapter="echarts", renderer_adapter="echarts")
    echarts["dependency_pins"].pop("vega")
    echarts["chartSpec"] = {"version": "2.1", "adapter": "vega_lite"}
    yield "adapter_conflict", echarts
    version_only = _vega_widget()
    version_only["chartSpec"] = {"version": "2.1"}
    yield "version_only_chart", version_only
    factor = {**_factor_widget(), "specVersion": "2.2", "renderMode": "chart_spec"}
    yield "factor_source_trading_query", {**factor, "query": {"strategy_id": "strat-1", "limit": 200}}
    for digest in ("latest", "*"):
        yield f"factor_digest_{digest}", {**factor, "query": {**_FACTOR_QUERY, "rule_digest": digest}}
    yield "trading_source_factor_query", _widget22(query=dict(_FACTOR_QUERY))
    yield "registry_version_list", _widget22(registryVersion=[_V4], registry_version=[_V4])
    yield None, {**factor, "query": dict(_FACTOR_QUERY)}  # exact 64-hex pin stays valid
    legacy = copy.deepcopy(plain)
    legacy["chartSpec"]["version"] = "2.1"  # agreeing aliases stay valid
    yield None, legacy


def test_conflicting_or_malformed_chart_version_and_adapter_refused_on_library_create():
    from .library_test_support import h
    client = _client()
    for patch, payload in _conflicting_chart_payloads():
        before = client.get(f"{_LIB}/search?scope=mine&page_size=50", headers=h()).json()["data"]
        r = _create(client, payload)
        assert r.status_code == (201 if patch is None else 422), (patch, r.text)
        if patch is not None:
            assert client.get(f"{_LIB}/search?scope=mine&page_size=50", headers=h()).json()["data"] == before, patch  # no write


_BAD_CONTAINERS22 = [(field, value) for field, values in (("query", ([], False, None, "", 0)),
                     ("interactions", ({}, False, None, "", 0, 1))) for value in values]


@pytest.mark.parametrize("field,value", _BAD_CONTAINERS22)
def test_widget22_malformed_containers_refused_without_library_write(field, value):
    from .library_test_support import h
    client = _client()
    r = _create(client, _widget22(**{field: value}))
    assert r.status_code == 422, r.text
    assert client.get(f"{_LIB}/search?scope=mine", headers=h()).json()["data"]["total"] == 0


def test_widget22_empty_interactions_and_legacy_empty_containers_stay_valid():
    client = _client()
    for payload in (_widget22(interactions=[]), _vega_widget(query=None), _vega_widget(interactions=None)):
        created = _create(client, payload)
        assert created.status_code == 201, created.text
        assert _publish(client, created).status_code == 201


def _template(*widgets):
    view = {"id": "view-1", "title": "v", "purpose": "p", "order": 1, "layoutTemplate": "grid",
            "widgets": [{**w, "id": f"{w['id']}_{i}"} for i, w in enumerate(widgets)]}
    return {"views": [view]}


def _factor22(**query):
    return {**_factor_widget(), "specVersion": "2.2", "renderMode": "chart_spec", "query": {**_FACTOR_QUERY, **query}}


@pytest.mark.parametrize("first,second", [
    (_factor22(), _factor22(rule_digest="8" * 64)),
    (_factor22(rule_digest="8" * 64), _factor22()),
    (_plugin_widget("1.0.0"), _plugin_widget("1.1.0")),
    (_plugin_widget("1.1.0"), _plugin_widget("1.0.0")),
], ids=["factor-7-8", "factor-8-7", "plugin-old-new", "plugin-new-old"])
def test_template_conflicting_dependency_pins_refused_without_write(first, second):
    from .library_test_support import h
    client = _client()
    r = _create(client, _template(first, second), kind="workspace_template")
    assert r.status_code == 422, r.text
    assert "conflicting" in r.text
    assert client.get(f"{_LIB}/search?scope=mine", headers=h()).json()["data"]["total"] == 0


@pytest.mark.parametrize("widget,lock_key", [(_factor22(), "factor_rules"), (_plugin_widget(), "plugins")])
def test_template_identical_dependency_pins_lock_once(widget, lock_key):
    client = _client()
    created = _create(client, _template(widget, widget), kind="workspace_template")
    assert created.status_code == 201, created.text
    release = _publish(client, created)
    assert release.status_code == 201, release.text
    assert len(release.json()["data"]["release"]["dependencyLock"][lock_key]) == 1


def _install_preview(client, release_id, ws, **body):
    from .library_test_support import h, idem
    return client.post(f"{_LIB}/installations/preview", headers=h(**{"Idempotency-Key": idem()}),
                       json={"releaseId": release_id, "workspaceId": ws["workspace"]["id"], **body})


def _apply(client, preview, ws):
    from .library_test_support import h, idem
    return client.post(f"{_LIB}/installations/apply", headers=h(**{"Idempotency-Key": idem(), "If-Match": ws["etag"]}),
                       json={"previewId": preview.json()["data"]["previewId"]})


def _slot_release(client, path):
    payload = _template(_factor22())
    payload["parameter_slots"] = [{"slot_id": "opt", "widget_id": "v4_factor_series_0", "path": path,
                                   "type": "string", "required": True}]
    release = _publish(client, _create(client, payload, kind="workspace_template"))
    assert release.status_code == 201, release.text
    return release.json()["data"]["release"]["releaseId"]


@pytest.mark.parametrize("path,value", [
    ("query.rule_digest", "8" * 64), ("query.rule_ref", "factor_other"), ("query.rule_ref", ""),
    ("query.rule_version", "other"), ("query.evaluator_semantics_version", "factor_rule_eval.v3"),
    ("query.parameters.window", "5d"),
])
def test_slot_binding_cannot_change_a_locked_factor_pin(path, value):
    from .library_test_support import h, make_workspace
    client = _client()
    ws = make_workspace(client)
    url = f"/bff/agora/trading-room/workspaces/{ws['workspace']['id']}"
    before = client.get(url, headers=h()).json()["data"]
    preview = _install_preview(client, _slot_release(client, path), ws, parameterBindings={"opt": value})
    assert preview.status_code == 422, preview.text
    assert preview.json()["detail"]["reason"] == "library_slot_invalid", preview.text
    assert client.get(url, headers=h()).json()["data"] == before


def test_slot_binding_of_instrument_installs():
    from .library_test_support import make_workspace
    client = _client()
    ws = make_workspace(client)
    preview = _install_preview(client, _slot_release(client, "query.instrument"), ws, parameterBindings={"opt": "2317"})
    assert preview.status_code == 201, preview.text
    applied = _apply(client, preview, ws)
    assert applied.status_code == 200, applied.text
    queries = [w["query"] for v in applied.json()["data"]["workspace"]["views"] for w in v["widgets"]
               if w["id"].startswith("v4_factor_series")]
    assert [(q["instrument"], q["rule_digest"]) for q in queries] == [("2317", "7" * 64)]


def _export(client, payload, kind="widget"):
    from .library_test_support import h, idem
    created = client.post(f"{_LIB}/assets", headers=h(**{"Idempotency-Key": idem()}),
                          json={"assetKind": kind, "title": "export proof", "payload": payload, "canExport": True})
    assert created.status_code == 201, created.text
    asset_id = created.json()["data"]["asset"]["assetId"]
    exported = client.post(f"{_LIB}/assets/{asset_id}/export", headers=h(**{"Idempotency-Key": idem()}))
    assert exported.status_code in (200, 201), exported.text
    return exported.json()["data"]["package"]


def _import(client, package):
    from .library_test_support import h, idem
    from .library_models import sha256_hex
    package = {k: v for k, v in package.items() if k != "package_sha256"}
    package["package_sha256"] = sha256_hex(package)
    return client.post(f"{_LIB}/import", headers=h(**{"Idempotency-Key": idem()}), json={"package": package})


def _mine(client):
    from .library_test_support import h
    return client.get(f"{_LIB}/search?scope=mine&page_size=50", headers=h()).json()["data"]["total"]


def _widget21():
    widget = _vega_widget(version="widget_registry.v2", specVersion="2.1", renderMode="chart_spec")
    widget["chartSpec"]["spec_version"] = "2.0"
    return widget


@pytest.mark.parametrize("kind,payload,schema", [
    ("widget", _vega_widget(), "widget_spec/v2"),
    ("widget", _vega_widget(spec_version="2.0"), "widget_spec/v2"),
    ("widget", _widget21(), "widget_spec/v2_1"),
    ("widget", _widget22(), "widget_spec/v2_2"),
    ("workspace_template", _template(_widget22()), "dashboard_recipe/v2"),
])
def test_publish_and_export_bind_schema_to_payload(kind, payload, schema):
    from .library_test_support import make_app
    from .store import TradingRoomStore

    store = TradingRoomStore()
    client = make_app(store)
    expected = f"https://pantheon/agora/{schema}"
    release = _publish(client, _create(client, payload, kind))
    assert release.status_code == 201, release.text
    assert release.json()["data"]["release"]["dependencyLock"]["content"]["canonical_schema_id"] == expected
    package = _export(client, payload, kind)
    assert package["canonical_schema_id"] == package["dependency_lock"]["content"]["canonical_schema_id"] == expected
    imported = _import(client, package)
    assert imported.status_code == 201, imported.text
    assert {rev["canonical_schema_id"] for rev in store.revisions.values()} == {expected}


def test_historical_release_read_keeps_original_lock_after_export():
    from .library_test_support import h, idem, make_app
    from .store import TradingRoomStore

    store = TradingRoomStore()
    client = make_app(store)
    created = client.post(f"{_LIB}/assets", headers=h(**{"Idempotency-Key": idem()}),
                          json={"assetKind": "widget", "title": "old", "payload": _widget21(), "canExport": True})
    release_id = _publish(client, created).json()["data"]["release"]["releaseId"]
    release = store.releases[release_id]
    revision = store.revisions[release["revision_id"]]
    # Simulate a pre-fix release whose 2.1 payload was recorded under the old constant.
    revision["canonical_schema_id"] = "https://pantheon/agora/widget_spec/v2"
    for row in (revision, release):
        row["dependency_lock"]["content"]["canonical_schema_id"] = revision["canonical_schema_id"]
    original = copy.deepcopy((revision, release))
    url = f"{_LIB}/releases/{release_id}"
    package = client.post(f"{url}/export", headers=h(**{"Idempotency-Key": idem()})).json()["data"]["package"]
    assert package["canonical_schema_id"] == "https://pantheon/agora/widget_spec/v2_1"
    assert _import(client, package).status_code == 201
    assert client.get(url, headers=h()).json()["data"]["release"]["dependencyLock"] == original[1]["dependency_lock"]
    assert (store.revisions[revision["revision_id"]], store.releases[release_id]) == original


@pytest.mark.parametrize("path,value", [
    ("canonical_schema_id", "https://pantheon/agora/widget_spec/latest"),
    ("canonical_schema_id", None),
    ("dependency_lock.content.canonical_schema_id", "https://pantheon/agora/widget_spec/v2_1"),
    ("dependency_lock.content", []),
    ("dependency_lock.content", {}),
    ("dependency_lock.lock_schema_version", "*"),
    ("dependency_lock.lock_schema_version", "2.0"),
    ("dependency_lock.content.content_sha256", "0" * 64),
    ("dependency_lock.registry", ["*"]),
    ("dependency_lock.plugins", ["latest"]),
    ("dependency_lock.vega_runtime", "*"),
    ("dependency_lock.factor_rules", 1),
])
def test_import_rejects_conflicting_identity_before_write(path, value):
    from .library_test_support import make_app
    from .store import TradingRoomStore

    store = TradingRoomStore()
    client = make_app(store)
    package = _export(client, _widget22())
    target = package
    *parents, key = path.split(".")
    for parent in parents:
        target = target[parent]
    target[key] = value
    before = _mine(client), set(store.assets), set(store.revisions)
    response = _import(client, package)  # recompute the outer digest to isolate the nested check
    assert response.status_code == 422, response.text
    assert (_mine(client), set(store.assets), set(store.revisions)) == before


def _definition(**patch):
    return lambda lock: lock["widget_definitions"][0].update(patch)


def _v3_registry(lock):
    version = "widget_registry.v3"
    lock["registry"] = {"registry_version": version, "registry_checksum": _checksum(version)}


@pytest.mark.parametrize("payload,tamper", [
    (_widget22(), _definition(widget_spec_version="latest")),
    (_widget22(), _definition(widget_spec_version="2.0")),
    (_widget22(), _definition(chart_spec_version="*")),
    (_widget22(), _definition(chart_spec_version="2.0")),
    (_widget22(), _definition(chart_spec_version="1.0")),  # "1.0" only from historical locks
    (_widget22(), _v3_registry),
    (_widget22(), lambda lock: lock.update(widget_definitions={})),
    (_widget22(), lambda lock: lock["vega_runtime"].update(adapter_contract_version="9.9.9")),
    (_factor22(), lambda lock: lock["factor_rules"][0].update(rule_digest="8" * 64)),
    (_plugin_widget(), lambda lock: lock["plugins"][0].update(plugin_version="1.0.0")),
], ids=["spec-latest", "spec-2.0", "chart-wildcard", "chart-2.0", "chart-1.0", "registry-v3", "definitions-shape",
        "vega", "factor", "plugin"])
def test_import_refuses_a_lock_that_conflicts_with_the_payload(payload, tamper):
    client = _client()
    package = _export(client, payload)
    tamper(package["dependency_lock"])
    before = _mine(client)
    r = _import(client, package)
    assert r.status_code == 422, r.text
    assert _mine(client) == before  # no write


def test_import_accepts_exact_and_historical_locks():
    client = _client()
    for payload in (_widget22(), _factor22(), _plugin_widget(), _vega_widget()):
        package = _export(client, payload)
        assert _import(client, package).status_code == 201
        lock = package["dependency_lock"]
        for definition in lock["widget_definitions"]:  # shape written before widget_spec_version existed
            definition.pop("widget_spec_version")
            definition["chart_spec_version"] = "1.0"
        lock.update(plugins=[], factor_rules=[], vega_runtime=None)
        package.pop("canonical_schema_id")
        lock.pop("lock_schema_version")
        lock["content"].pop("content_sha256")
        r = _import(client, package)
        assert r.status_code == 201, r.text


def _chartless22(widget_type, source, mode):
    base = _plugin_widget() if mode == "plugin" else _common("v4_builtin", widget_type, source, {}, [])
    widget = {**base, "widgetType": widget_type, "dataSource": source, "specVersion": "2.2", "renderMode": mode,
              "query": {"strategy_id": "strat-1", "limit": 200}, "interactions": [], "registryVersion": _V4,
              "registryChecksum": _checksum(_V4)}
    widget.pop("chartSpec")
    widget.setdefault("dependencyPins", {"registry": {"version": _V4, "checksum": _checksum(_V4)}})
    return widget


@pytest.mark.parametrize("widget", [
    _chartless22("servant_assessment", "agora.strategy.summary", "builtin"),
    _chartless22("candidate_funnel", "agora.candidate.members", "plugin"),
], ids=["builtin", "plugin"])
def test_chartless_widget22_saves_publishes_and_installs_without_a_dummy_chart(widget):
    from .library_test_support import make_workspace
    client = _client()
    ws = make_workspace(client)
    created = _create(client, widget)
    assert created.status_code == 201, created.text
    release = _publish(client, created)
    assert release.status_code == 201, release.text
    definition = release.json()["data"]["release"]["dependencyLock"]["widget_definitions"][0]
    assert definition["widget_spec_version"] == "2.2" and "chart_spec_version" not in definition
    preview = _install_preview(client, release.json()["data"]["release"]["releaseId"], ws)
    assert preview.status_code == 201, preview.text
    applied = _apply(client, preview, ws)
    assert applied.status_code == 200, applied.text
    installed = [w for v in applied.json()["data"]["workspace"]["views"] for w in v["widgets"]
                 if w["id"].startswith(widget["id"])]
    assert len(installed) == 1 and "chartSpec" not in installed[0] and installed[0]["specVersion"] == "2.2"
    assert _create(client, _widget22(chartSpec=None)).status_code == 422
    missing = _widget22()
    missing.pop("chartSpec")  # chart_spec render mode still requires a chart
    assert _create(client, missing).status_code == 422


def _change_install(client, previous, action):
    from .library_test_support import h, idem
    installation = previous.json()["data"]["installation"]["installationId"]
    url = f"{_LIB}/installations/{installation}/{action}"
    preview = client.post(f"{url}-preview", headers=h(**{"Idempotency-Key": idem()}), json={})
    assert preview.status_code == 201, preview.text
    return client.post(f"{url}-apply", headers=h(**{"Idempotency-Key": idem(), "If-Match": previous.headers["etag"]}),
                       json={"previewId": preview.json()["data"]["previewId"]})


@pytest.fixture
def plugin_registry(tmp_path, monkeypatch):
    """Exercise the real loader with an isolated descriptor before publication."""
    from .. import widget_registry as registry
    from .routes import common

    version = "widget_registry.v99"
    entries, _ = registry.load_registry(_V4)
    desc = entries["candidate_funnel"]["plugin"]
    desc.update(_plugin_pin("1.2.0"), source_digest=_ARTIFACT_120["source_digest"])
    path = tmp_path / "test-registry.json"
    path.write_text(json.dumps({"registry_version": version, "entries": list(entries.values())}))
    monkeypatch.setitem(registry.REGISTRY_RELEASE_FILES, version, str(path))
    monkeypatch.setattr(common, "_PINNED_REGISTRY_CACHE", {})
    return version


@pytest.mark.parametrize("field,value,code", [
    ("plugin_version", "1.2.1", "PLUGIN_PIN_MISMATCH"),
    ("artifact_digest", _ARTIFACT_120["source_digest"], "PLUGIN_DIGEST_MISMATCH"),
    ("artifact_digest", _LEGACY_DIGESTS["1.1.0"], "PLUGIN_DIGEST_MISMATCH"),
    ("host_api_version", "1.0.1", "PLUGIN_PIN_MISMATCH"),
])
def test_plugin_120_rejects_mismatched_pins(plugin_registry, field, value, code):
    from ..widget_registry import load_registry, plugin_pin_errors

    widget = _plugin_widget("1.2.0", registry=plugin_registry)
    widget["plugin"][field] = widget["dependencyPins"]["plugin"][field] = value
    desc = load_registry(plugin_registry)[0]["candidate_funnel"]["plugin"]
    assert [(e["path"], e["code"]) for e in plugin_pin_errors(widget["plugin"], desc)] == [(f"plugin.{field}", code)]
    refused = _create(_client(), widget)
    assert refused.status_code == 422 and _reason(refused)[0] == "library_schema_or_registry_incompatible"


def test_plugin_120_library_runtime_lifecycle(plugin_registry):
    from ...auth.policy import bff_error
    from ..widget_registry import approved_plugin_release, load_registry
    from ..widget_runtime_records import MemoryPluginRuntimeRecordStore, compute_artifact_digest
    from ..widget_runtime_status import create_widget_runtime_status_router
    from .library_test_support import Clock, h, idem, make_app, make_workspace
    from .store import TradingRoomStore

    entries, checksum = load_registry(plugin_registry)
    desc = entries["candidate_funnel"]["plugin"]
    for version, digest in _PLUGIN_DIGESTS.items():
        release = approved_plugin_release(desc, version)
        assert release["artifact_digest"] == digest and release["host_api_version"] == "1.0.0"
    assert desc["source_digest"] == _ARTIFACT_120["source_digest"]
    assert compute_artifact_digest(_ARTIFACT_120) == _PLUGIN_DIGESTS["1.2.0"]
    assert _create(_client(), _plugin_widget("1.2.0", registry=_V4)).status_code == 422

    clock, store = Clock("2026-12-21T00:00:00Z"), TradingRoomStore()
    records = MemoryPluginRuntimeRecordStore(clock=clock)
    records.create_proposal(
        proposal_id="test-funnel", widget_type="candidate_funnel", source_repo="ajoe734/execute-plans",
        source_pr_ref="PR#1247", source_commit_sha="d82926295fbafabb3ac7c22ecef60aeef1bb289c",
        artifact_manifest=_ARTIFACT_120, required_data_sources=["agora.candidate.members"],
        allowed_interactions=["filter_workspace"], sensitivity="user_private", proposer_id="test-owner",
    )
    records.review_proposal("test-funnel", decision="approved", reviewer_id="test-peer", review_decision_ref="test://review")
    records.register_release_state(proposal_id="test-funnel", registry_version=plugin_registry,
                                   registry_checksum=checksum, actor_id="test-release", initial_state="active")
    client = make_app(store, clock)
    client.app.include_router(create_widget_runtime_status_router(
        extract_identity=lambda _: {"user_id": "u1", "tenant_id": "t1", "session_id": "s-u1", "roles": []},
        require_read_role=lambda _: None, bff_error=bff_error, utc_now=clock,
        trading_room_store=store, plugin_record_store=records,
    ))

    def status(wid, revision, widget_id, **extra):
        return client.post("/bff/agora/widget-runtime/status", headers=h(), json={
            "request_version": "1.0", "context": {"kind": "workspace", "id": wid, "revision": revision},
            "widget_ids": [widget_id], **extra,
        })

    def check(response, published, payload, previous_revision, decision, reason):
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        wid = data["workspace"]["id"]
        lock = published["dependencyLock"]
        pin = payload["dependencyPins"]["plugin"]
        assert lock["plugins"] == [{"widget_type": "candidate_funnel", **pin}]
        assert lock["registry"] == {"registry_version": plugin_registry, "registry_checksum": checksum}
        assert data["installation"]["dependencyLock"] == lock
        reloaded = client.get(f"/bff/agora/trading-room/workspaces/{wid}", headers=h())
        assert reloaded.status_code == 200, reloaded.text
        revision = response.headers["etag"]
        assert reloaded.headers["etag"] == revision != previous_revision
        installed_ids = []
        for workspace in (data["workspace"], reloaded.json()["data"]):
            widget, = [w for v in workspace["views"] for w in v["widgets"] if w["id"].startswith(payload["id"])]
            installed_ids.append(widget["id"])
            assert widget["plugin"] == payload["plugin"]
            assert widget["dependencyPins"] == payload["dependencyPins"]
            assert (widget["registryVersion"], widget["registryChecksum"]) == (plugin_registry, checksum)
        widget_id, reloaded_id = installed_ids
        assert widget_id == reloaded_id
        assert status(wid, previous_revision, widget_id).status_code == 409
        result = status(wid, revision, widget_id)
        assert result.status_code == 200, result.text
        runtime = result.json()["data"]
        assert runtime["context_revision"] == revision
        assert runtime["items"] == [{"widget_id": widget_id, **pin, "decision": decision, "reason_code": reason}]
        return runtime

    # Legacy catalog pins are source-only. Admission cannot create an active graph record.
    ws = make_workspace(client)
    old = _plugin_widget("1.1.0", registry=plugin_registry)
    new = _plugin_widget("1.2.0", registry=plugin_registry)
    created = _create(client, old)
    first = _publish(client, created).json()["data"]["release"]
    applied = _apply(client, _install_preview(client, first["releaseId"], ws), ws)
    check(applied, first, old, ws["etag"], "unavailable", "ARTIFACT_UNAVAILABLE")

    url = f"{_LIB}/assets/{created.json()['data']['asset']['assetId']}"
    etag = client.get(url, headers=h()).headers["etag"]
    patch = client.patch(url, headers=h(**{"Idempotency-Key": idem(), "If-Match": etag}), json={"payload": new})
    assert patch.status_code == 200, patch.text
    second = _publish(client, patch).json()["data"]["release"]
    upgraded = _change_install(client, applied, "upgrade")
    check(upgraded, second, new, applied.headers["etag"], "allow", None)
    rolled_back = _change_install(client, upgraded, "rollback")
    check(rolled_back, first, old, upgraded.headers["etag"], "unavailable", "ARTIFACT_UNAVAILABLE")

    fresh = make_workspace(client, strategy="strat-fresh")
    installed = _apply(client, _install_preview(client, second["releaseId"], fresh), fresh)
    active = check(installed, second, new, fresh["etag"], "allow", None)
    records.revoke_release(_PLUGIN_ID, "1.2.0", actor_id="test-revoke")
    result = status(fresh["workspace"]["id"], installed.headers["etag"], active["items"][0]["widget_id"],
                    known_status_revision=active["status_revision"])
    assert result.status_code == 200, result.text
    revoked = result.json()["data"]
    assert revoked["context_revision"] == active["context_revision"]
    assert revoked["status_revision"] != active["status_revision"]
    assert revoked["items"] == [{**active["items"][0], "decision": "blocked_revoked",
                                 "reason_code": "PLUGIN_RELEASE_REVOKED"}]


def test_plugin_120_drift_checks_the_pin_selected_by_runtime(plugin_registry):
    from ..widget_registry import _plugin_release_drift, load_registry

    desc = load_registry(plugin_registry)[0]["candidate_funnel"]["plugin"]
    assert not _plugin_release_drift(desc)
    assert _plugin_release_drift(dict(desc, artifact_digest=desc["source_digest"]))
    for version in ("1.1.0", "1.2.0"):
        conflict = {**_plugin_pin(version), "host_api_version": "1.0.1"}
        assert _plugin_release_drift(dict(desc, approved_versions=[*desc["approved_versions"], conflict]))
