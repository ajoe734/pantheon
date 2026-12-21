"""Agora contracts for immutable Registry v1 through v5 and the v2.3 schema bundle."""
import hashlib
import json
from pathlib import Path

import jsonschema
import pytest

from scripts import agora_schema_bundle as bundle
from services.control_plane.bff.agora import widget_registry as wr

SPECS = bundle.AGORA_SPECS
V3_1 = SPECS / "v3_1"
V2_SHA = "sha256:b0fc1962165f85580ad9115f9177dc1c524e1e3436674ac48f3d12f9d2b06225"
V3_SHA = "sha256:54c230d014705382632182bbec96571fa4165588c9cf82089a18941d46502e2f"
V4_SHA = "sha256:6ade78cd9a073ab390d416fe9fe412c62ff03fbe35773417cf8314cf362861bc"
V5_SHA = "sha256:2a97ed76f9a2346c0ddd4ebe6724379747747e4b3e9f9210bbbcc5e2fb2b697b"
V1_SHA = "sha256:add7f379f4ff1f3c0c0930a566a269897cd497fb22ef53bbdfecb2b1d85c34d4"


def _sha(path):
    return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _validator(key):
    return jsonschema.Draft7Validator(wr._bundled_schema(key))


def _def_validator(schema_key, name):
    s = wr._schema(schema_key)
    return jsonschema.Draft7Validator({"definitions": s["definitions"], "$ref": f"#/definitions/{name}"})


# ── Registry bytes / pins ──────────────────────────────────────────────────
def test_v2_is_original_42_entry_bytes():
    assert _sha(SPECS / "widget_registry.v2.json") == V2_SHA
    entries, checksum = wr.load_registry("widget_registry.v2")
    assert len(entries) == 42 and "factor_series" not in entries and checksum == V2_SHA


def test_existing_v1_and_v2_pins_pass_canonical_revalidation():
    assert wr.resolve_registry_pin("widget_registry.v1", V1_SHA)[1] == V1_SHA
    entries, checksum = wr.resolve_registry_pin("widget_registry.v2", V2_SHA)
    assert checksum == V2_SHA and len(entries) == 42


def test_v3_pin_validates_and_is_v2_plus_factor_series():
    v2, _ = wr.load_registry("widget_registry.v2")
    v3, checksum = wr.resolve_registry_pin("widget_registry.v3", _sha(SPECS / "widget_registry.v3.json"))
    assert len(v3) == 43 and set(v3) == set(v2) | {"factor_series"}
    assert all(v3[k] == v2[k] for k in v2), "v3 must not alter any v2 entry"
    fs = v3["factor_series"]
    assert fs["allowed_data_sources"] == ["agora.factor.series"] and "vega_lite" in fs["allowed_renderer_adapters"]
    assert checksum != V2_SHA


@pytest.mark.parametrize("version,checksum,code", [
    ("widget_registry.v2", "sha256:" + "0" * 64, "REGISTRY_CHECKSUM_MISMATCH"),
    ("widget_registry.v2", V2_SHA.split(":")[1], "REGISTRY_CHECKSUM_MALFORMED"),
    ("widget_registry.v2", V2_SHA.upper(), "REGISTRY_CHECKSUM_MALFORMED"),
    ("widget_registry.v9", V2_SHA, "REGISTRY_VERSION_UNSUPPORTED"),
    ("latest", V2_SHA, "REGISTRY_VERSION_UNSUPPORTED"),
    ("widget_registry.v3", "sha256:a58865fa5718983e180de851840f375cb5ea91c3a9418807964157155b3ccd28", "REGISTRY_CHECKSUM_MISMATCH"),
])
def test_pin_negatives_fail_closed(version, checksum, code):
    with pytest.raises(wr.RegistryPinError) as e:
        wr.resolve_registry_pin(version, checksum)
    assert e.value.code == code


def test_manifest_and_drift_clean():
    manifest = json.loads((SPECS / "widget_registry.release.json").read_text())
    assert [(r["registry_version"], r["sha256"]) for r in manifest["releases"]] == [
        ("widget_registry.v1", V1_SHA), ("widget_registry.v2", V2_SHA), ("widget_registry.v3", V3_SHA),
        ("widget_registry.v4", V4_SHA), ("widget_registry.v5", V5_SHA)]
    assert wr.check_registry_drift() == []
    assert wr.DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS == "widget_registry.v2"


def test_v1_v2_v3_stay_byte_identical_and_v4_is_v3_plus_the_approved_plugin():
    assert _sha(SPECS / "widget_registry.v3.json") == V3_SHA
    v3, _ = wr.load_registry("widget_registry.v3")
    v4, checksum = wr.resolve_registry_pin("widget_registry.v4", _sha(SPECS / "widget_registry.v4.json"))
    assert len(v4) == 43 and {k for k in v4 if v4[k] != v3[k]} == {"candidate_funnel"}
    funnel = v4["candidate_funnel"]
    assert "plugin" in funnel["allowed_renderer_adapters"] and funnel["plugin"]["plugin_id"] == "candidate-funnel-bars"
    assert {v["plugin_version"] for v in funnel["plugin"]["approved_versions"]} == {"1.0.0", "1.1.0"}
    assert checksum not in (V1_SHA, V2_SHA, V3_SHA)
    with pytest.raises(wr.RegistryPinError):
        wr.resolve_registry_pin("widget_registry.v4", V3_SHA)


def test_v4_plugin_descriptor_pins_the_reviewed_catalog_digests():
    # The reviewed catalog lives in the frontend repo; the descriptor pins its exact digests.
    funnel = wr.load_registry("widget_registry.v4")[0]["candidate_funnel"]["plugin"]
    assert {v["plugin_version"]: v["artifact_digest"] for v in funnel["approved_versions"]} == {
        "1.0.0": "sha256:ddf23df16870634563a922d3fad0a33012ef32cc0b2a330e05d12b3d701e069d",
        "1.1.0": "sha256:f474cdac54732f94ebd8607cf9bbf0502502415c9320246323f207f0904c714f"}
    assert funnel["plugin_version"] == "1.1.0" and funnel["host_api_version"] == "1.0.0"


# ── v2.3 schemas ───────────────────────────────────────────────────────────
CHART = {"spec_version": "2.1", "chart": {"node_type": "leaf", "node_id": "root", "kind": "line", "encodings": {
    "x": {"field": "timestamp", "type": "temporal"}, "y": {"field": "value", "type": "quantitative"}}},
    "interactions": [{"kind": "cross_highlight", "params": {"group_id": "g1"}}]}
FACTOR_QUERY = {"rule_ref": "r1", "rule_digest": "d" * 8, "evaluator_semantics_version": "factor_rule_eval.v2",
                "dataset_ref": "ds", "instrument": "2330", "frequency": "1d",
                "window": {"start": "2026-01-01T00:00:00Z", "end": "2026-02-01T00:00:00Z"}}


def _widget():
    _, ck = wr.load_registry("widget_registry.v3")
    return {"spec_version": "2.2", "widget_id": "w1", "widget_type": "factor_series", "title": "t",
            "data_source_id": "agora.factor.series", "query": dict(FACTOR_QUERY), "interactions": [],
            "sensitivity": "user_private", "can_export": False, "registry_version": "widget_registry.v3",
            "registry_checksum": ck, "render_mode": "chart_spec", "chart_spec": json.loads(json.dumps(CHART)),
            "renderer_adapter": "echarts", "version": 1, "created_at": "2026-12-08T00:00:00Z",
            "dependency_pins": {"registry": {"version": "widget_registry.v3", "checksum": ck}}}


def test_chart_spec_21_params_only():
    v = _validator("chart_v2_1")
    assert not list(v.iter_errors(CHART))
    for bad_key in ("args", "payload"):
        c = json.loads(json.dumps(CHART)); c["interactions"] = [{"kind": "cross_highlight", bad_key: {"group_id": "g1"}}]
        assert list(v.iter_errors(c)), bad_key
    c = json.loads(json.dumps(CHART)); c["interactions"][0]["args"] = {"group_id": "g1"}
    assert list(v.iter_errors(c))
    c = json.loads(json.dumps(CHART)); c["spec_version"] = "2.0"
    assert list(v.iter_errors(c))
    # published 2.0 reader still takes args only
    old = json.loads(json.dumps(CHART)); old["spec_version"] = "2.0"; old["interactions"] = [{"kind": "cross_highlight", "args": {"group_id": "g1"}}]
    assert not list(_validator("chart_v2").iter_errors(old))


def test_widget_spec_22_positive_and_negatives():
    v = _validator("widget_v2_2")
    assert not list(v.iter_errors(_widget()))
    w = _widget(); w["chart_spec"]["spec_version"] = "2.0"; assert list(v.iter_errors(w))
    w = _widget(); w["query"] = {"filters": {}}; assert list(v.iter_errors(w))
    w = _widget(); w["renderer_adapter"] = "recharts"; assert list(v.iter_errors(w))
    w = _widget(); w["registry_checksum"] = "a" * 64; assert list(v.iter_errors(w))
    w = _widget(); w["registry_version"] = "latest"; assert list(v.iter_errors(w))
    w = _widget(); w["interactions"] = [{"kind": "open_candidate", "args": {"id": "x"}}]; assert list(v.iter_errors(w))
    w = _widget(); w["interactions"] = [{"kind": "open_candidate", "params": {"id": "x"}}]; assert not list(v.iter_errors(w))
    w = _widget(); w["spec_version"] = "2.1"; assert list(v.iter_errors(w))


def test_data_v2_factor_validity_reason():
    pt = _def_validator("data_v2", "FactorPointV2")
    assert not list(pt.iter_errors({"timestamp": "2026-01-01T00:00:00Z", "value": 0.0, "validity_reason": None}))
    assert not list(pt.iter_errors({"timestamp": "2026-01-01T00:00:00Z", "value": None, "validity_reason": "zero_variance"}))
    assert list(pt.iter_errors({"timestamp": "2026-01-01T00:00:00Z", "value": None, "validity_reason": None}))
    assert list(pt.iter_errors({"timestamp": "2026-01-01T00:00:00Z", "value": 1.0, "validity_reason": "missing_input"}))
    assert list(pt.iter_errors({"timestamp": "2026-01-01T00:00:00Z", "value": 1.0}))
    q = _def_validator("data_v2", "FactorSeriesQueryV2")
    assert not list(q.iter_errors(FACTOR_QUERY))
    assert list(q.iter_errors({**FACTOR_QUERY, "evaluator_semantics_version": "factor_rule_eval.v1"}))
    assert list(q.iter_errors({**FACTOR_QUERY, "extra": 1}))
    req = _def_validator("data_v2", "WidgetDataQueryRequestV2")
    _, ck = wr.load_registry("widget_registry.v3")
    ok = {"request_version": "2.0", "widget_type": "factor_series", "data_source_id": "agora.factor.series", "query": FACTOR_QUERY,
          "registry_version": "widget_registry.v3", "registry_checksum": ck}
    assert not list(req.iter_errors(ok))
    assert list(req.iter_errors({**ok, "tenant_id": "x"}))
    assert not list(_def_validator("data_v2", "TradingSourceQueryV2").iter_errors({"limit": 10000}))
    assert list(_def_validator("data_v2", "TradingSourceQueryV2").iter_errors({"limit": 10001}))


def test_plugin_manifest_and_status_schemas():
    m = {"manifest_version": "1.0", "plugin_id": "candidate-funnel-bars", "plugin_version": "1.1.0", "host_api_version": "1",
         "source_digest": "sha256:" + "1" * 64, "build_recipe_digest": "sha256:" + "2" * 64, "entry": "index.js",
         "files": [{"path": "index.js", "kind": "js", "bytes": 10, "sha256": "3" * 64}]}
    v = _def_validator("plugin_v1", "PluginArtifactManifestV1")
    assert not list(v.iter_errors(m))
    for bad in ({**m, "entry": "../x.js"}, {**m, "extra": 1}, {**m, "files": [{**m["files"][0], "kind": "wasm"}]}):
        assert list(v.iter_errors(bad))
    req = _def_validator("plugin_v1", "PluginRuntimeStatusRequestV1")
    r = {"request_version": "1.0", "context": {"kind": "workspace", "id": "ws", "revision": "r1"}, "widget_ids": ["a", "b"]}
    assert not list(req.iter_errors(r))
    assert list(req.iter_errors({**r, "widget_ids": ["a", "a"]}))
    assert list(req.iter_errors({**r, "tenant_id": "t"}))
    resp = _def_validator("plugin_v1", "PluginRuntimeStatusResponseV1")
    item = {"widget_id": "a", "plugin_id": "p", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "a" * 64,
            "host_api_version": "1", "decision": "allow", "reason_code": None}
    base = {"status_version": "1.0", "mode": "full", "context_revision": "r1", "request_hash": "sha256:" + "b" * 64,
            "status_revision": "sha256:" + "c" * 64, "checked_at": "2026-12-08T00:00:00Z", "valid_until": "2026-12-08T00:01:00Z"}
    assert not list(resp.iter_errors({**base, "items": [item]}))
    assert list(resp.iter_errors(base))
    assert not list(resp.iter_errors({**base, "mode": "unchanged"}))
    assert list(resp.iter_errors({**base, "mode": "unchanged", "items": [item]}))
    assert list(resp.iter_errors({**base, "items": [{**item, "reason_code": "PLUGIN_RELEASE_REVOKED"}]}))


def test_library_v1_1_requires_prefixed_registry_pin():
    v = _def_validator("library_v1_1", "LibraryDependencyLockV1")
    lock = {"registry": {"registry_version": "widget_registry.v3", "registry_checksum": V2_SHA}, "content": {"canonical_schema_id": "x"}}
    assert not list(v.iter_errors(lock))
    lock["registry"]["registry_checksum"] = "deadbeef"
    assert list(v.iter_errors(lock))


# ── bundle ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("minor,count", [(16, 3), (17, 4), (18, 5)])
def test_bundle_chain_pins_exact_registry_history(minor, count):
    idx = json.loads((SPECS / f"bundle_index.v1_{minor}.json").read_bytes())
    assert idx["bundle_version"] == f"1.{minor}"
    assert idx["extends"]["bundle_version"] == f"1.{minor - 1}"
    assert idx["extends"]["bundle_path"] == f"services/control-plane/specs/agora/bundle_index.v1_{minor - 1}.json"
    assert idx["openapi"]["path"].endswith("agora_v1_14.openapi.yaml")
    assert bundle.verify_index(idx)
    manifest = SPECS / "widget_registry.release.json"
    rows = json.loads(manifest.read_bytes())["releases"][:count]
    assert idx["registry_releases"] == {r["registry_version"]: r["sha256"] for r in rows}
    # Reconstruct each historical manifest to catch changes to old release metadata too.
    historical = (json.dumps({"releases": rows}, indent=2) + "\n").encode()
    pin = idx["files"]["specs/agora/widget_registry.release.json"]
    assert pin == hashlib.sha256(historical).hexdigest()
    assert f"specs/agora/widget_registry.v{count}.json" in idx["files"]
    assert f"specs/agora/v3_1/widget_registry_v{count}.schema.json" in idx["files"]
    if minor == 18:
        assert pin == _sha(manifest).split(":")[1]
        assert idx["extends"]["bundle_index_sha256"] == "a6260accc859fe3a7c34d78f458aa5eed316cd2e2985a4ea32f79901342d7b65"


def test_bundle_v1_18_complete():
    members = set()
    for minor in (16, 17, 18):
        members.update(json.loads((SPECS / f"bundle_index.v1_{minor}.json").read_bytes())["files"])
    for key in ("chart_v2_1", "widget_v2_2", "data_v2", "plugin_v1", "library_v1_1", "registry_v3", "registry_v4", "registry_v5"):
        assert "specs/agora/" + str(Path(wr._SUCCESSOR_SCHEMA_FILES.get(key) or wr._SCHEMA_FILES[key]).relative_to(SPECS)) in members, key
    for v in ("v1", "v2", "v3", "v4", "v5"):
        assert f"specs/agora/widget_registry.{v}.json" in members
    assert "specs/agora/widget_registry.release.json" in members
    # every released schema member of every schema key is in the bundle
    for p in [*wr._SCHEMA_FILES.values(), *wr._SUCCESSOR_SCHEMA_FILES.values()]:
        assert "specs/agora/" + str(Path(p).relative_to(SPECS)) in members, p
