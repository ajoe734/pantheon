"""WP-2A: WidgetSpec 2.1 / ChartSpec 2.0 / widget_registry.v2 contract + drift tests."""
import copy
import hashlib
import json
import os

import pytest

from services.control_plane.bff.agora import widget_registry as wr

V2 = "widget_registry.v2"
V3 = "widget_registry.v3"
FLOW = "branch_flow_price_overlay"


def _chart():
    return {
        "spec_version": "2.0",
        "chart": {"node_type": "layer", "node_id": "root", "children": [
            {"node_type": "leaf", "node_id": "price", "kind": "line", "encodings": {
                "x": {"field": "trade_date", "type": "temporal"}, "y": {"field": "close", "type": "quantitative"}}},
            {"node_type": "leaf", "node_id": "flow", "kind": "area", "encodings": {
                "x": {"field": "trade_date", "type": "temporal"}, "y": {"field": "cumulative_net_value", "type": "quantitative"}}},
        ]},
        "selections": [{"selection_id": "brush", "type": "interval", "fields": ["trade_date"], "encodings": ["x"], "resolve": "global", "group_id": "g1"}],
        "interactions": [{"kind": "cross_highlight", "args": {"group_id": "g1"}}],
    }


def _widget(reg=V2):
    entries, checksum = wr.load_registry(reg)
    e = entries[FLOW]
    return {
        "spec_version": "2.1", "widget_id": "w1", "widget_type": FLOW, "title": "t",
        "data_source_id": e["allowed_data_sources"][0], "query": {"filters": {}, "limit": 100},
        "registry_version": reg, "registry_checksum": checksum, "render_mode": "chart_spec",
        "chart_spec": _chart(), "renderer_adapter": "echarts",
        "dependency_pins": {"registry": {"version": reg, "checksum": checksum}},
        "interactions": [{"kind": "cross_highlight", "args": {"group_id": "g1"}}],
        "sensitivity": e["sensitivity"], "can_export": False, "version": 1,
        "created_at": "2026-12-07T00:00:00Z",
    }


def codes(res):
    return {e["code"] for e in res["errors"]}


# ── positive ────────────────────────────────────────────────────────────────
def test_widget21_positive():
    res = wr.validate_widget_spec_v21(_widget())
    assert res["valid"], res["errors"]


def test_widget21_vega_adapter_positive_with_pins():
    w = _widget()
    w["renderer_adapter"] = "vega_lite"
    w["dependency_pins"]["vega"] = {"vega_lite": "5.21.0", "vega": "5.30.0", "vega_interpreter": "1.1.1"}
    assert wr.validate_widget_spec_v21(w)["valid"]


# ── ChartSpec 2.0 negatives ────────────────────────────────────────────────
def test_chart_neg_unknown_top_prop_raw_vega():
    c = _chart(); c["vega"] = {"mark": "bar"}
    assert "SCHEMA_ADDITIONAL_PROPERTY" in {e["code"] for e in wr.validate_chart_spec_v2(c)}


def test_chart_neg_depth5():
    leaf = _chart()["chart"]["children"][0]
    node = leaf
    for i in range(4):
        node = {"node_type": "layer", "node_id": f"l{i}", "children": [node]}
    c = {"spec_version": "2.0", "chart": node}
    assert "CHART_DEPTH_EXCEEDED" in {e["code"] for e in wr.validate_chart_spec_v2(c)}


def test_chart_neg_leaf9():
    leaf = _chart()["chart"]["children"][0]
    kids = []
    for i in range(9):
        k = copy.deepcopy(leaf); k["node_id"] = f"n{i}"; kids.append(k)
    # 9 leaves via two concats (each <= 8 children)
    c = {"spec_version": "2.0", "chart": {"node_type": "concat", "node_id": "root", "direction": "vertical", "children": [
        {"node_type": "concat", "node_id": "a", "direction": "vertical", "children": kids[:5]},
        {"node_type": "concat", "node_id": "b", "direction": "vertical", "children": kids[5:]}]}}
    assert "CHART_LEAF_LIMIT_EXCEEDED" in {e["code"] for e in wr.validate_chart_spec_v2(c)}


def test_chart_neg_dup_node_id():
    c = _chart(); c["chart"]["children"][1]["node_id"] = "price"
    assert "CHART_NODE_ID_DUPLICATE" in {e["code"] for e in wr.validate_chart_spec_v2(c)}


@pytest.mark.parametrize("mutate", [
    lambda c: c["chart"]["children"][0]["encodings"]["y"].update(field="datum.x*2"),
    lambda c: c["chart"]["children"][0].update(transforms=[{"type": "filter", "params": {"expr": "datum.a>1"}}]),
])
def test_chart_neg_expression(mutate):
    c = _chart(); mutate(c)
    assert "CHART_FORBIDDEN_EXPRESSION" in {e["code"] for e in wr.validate_chart_spec_v2(c)}


def test_chart_neg_url_option():
    c = _chart(); c["chart"]["children"][0]["options"] = {"logo": "https://x"}
    assert "SCHEMA_ADDITIONAL_PROPERTY" in {e["code"] for e in wr.validate_chart_spec_v2(c)}


def test_chart_neg_v1_params_name():
    c = _chart(); c["interactions"] = [{"kind": "cross_highlight", "params": {"group_id": "g1"}}]
    assert wr.validate_chart_spec_v2(c)


def test_chart_neg_field_not_in_registry():
    entry = wr.load_registry(V2)[0][FLOW]
    c = _chart(); c["chart"]["children"][0]["encodings"]["y"]["field"] = "secret_col"
    assert "FIELD_NOT_REGISTERED" in {e["code"] for e in wr.validate_chart_spec_v2(c, entry)}


def test_chart_neg_unknown_version_never_newest():
    c = _chart(); c["spec_version"] = "2.5"
    assert [e["code"] for e in wr.validate_chart_spec_v2(c)] == ["SPEC_VERSION_UNSUPPORTED"]


def test_chart_composition_disallowed_for_non_flow_entry():
    entries, _ = wr.load_registry(V2)
    other = next(e for e in entries.values() if not e["allowed_composition"]["layer"])
    assert "COMPOSITION_NOT_ALLOWED" in {e["code"] for e in wr.validate_chart_spec_v2(_chart(), other)}


# ── WidgetSpec 2.1 negatives ───────────────────────────────────────────────
def test_widget_neg_unknown_version():
    for bad in ("2.5", "latest", "2.*", "2"):
        w = _widget(); w["spec_version"] = bad
        assert codes(wr.validate_widget_spec_any(w)) == {"SPEC_VERSION_UNSUPPORTED"}, bad


def test_widget_neg_unknown_registry_version():
    w = _widget(); w["registry_version"] = "widget_registry.v9"
    assert codes(wr.validate_widget_spec_v21(w)) == {"REGISTRY_VERSION_UNSUPPORTED"}


def test_widget_neg_checksum_mismatch():
    w = _widget(); bad = "sha256:" + "0" * 64
    w["registry_checksum"] = bad; w["dependency_pins"]["registry"]["checksum"] = bad
    assert "REGISTRY_CHECKSUM_MISMATCH" in codes(wr.validate_widget_spec_v21(w))


def test_widget_neg_pin_mismatch():
    w = _widget(); w["dependency_pins"]["registry"]["checksum"] = "sha256:" + "1" * 64
    assert "PIN_MISMATCH" in codes(wr.validate_widget_spec_v21(w))


def test_widget_neg_renderer_mismatch():
    w = _widget(); w["render_mode"] = "builtin"; del w["chart_spec"]
    assert "RENDERER_MISMATCH" in codes(wr.validate_widget_spec_v21(w))


def test_widget_neg_adapter_not_allowed():
    entries, checksum = wr.load_registry(V2)
    other = next(t for t, e in entries.items() if e["renderer"] == "chart_spec" and "vega_lite" not in e["allowed_renderer_adapters"])
    w = _widget(); w["widget_type"] = other
    w["data_source_id"] = entries[other]["allowed_data_sources"][0]
    w["sensitivity"] = "restricted"; w.pop("chart_spec"); w["renderer_adapter"] = "vega_lite"
    w["dependency_pins"]["vega"] = {"vega_lite": "5", "vega": "5", "vega_interpreter": "1"}
    assert "ADAPTER_NOT_ALLOWED" in codes(wr.validate_widget_spec_v21(w))


def test_widget_neg_chart_version_mismatch():
    w = _widget(); w["chart_spec"] = {"spec_version": "1.0", "kind": "line", "encodings": {}}
    assert "CHART_VERSION_MISMATCH" in codes(wr.validate_widget_spec_v21(w))


def test_widget_neg_raw_vega_and_unknown_fields():
    w = _widget(); w["vega_spec"] = {"mark": "bar"}
    assert "SCHEMA_ADDITIONAL_PROPERTY" in codes(wr.validate_widget_spec_v21(w))


def test_widget_neg_forbidden_interaction():
    w = _widget(); w["interactions"] = [{"kind": "place_order"}]
    assert wr.validate_widget_spec_v21(w)["valid"] is False


def test_widget_neg_oversize():
    w = _widget(); w["description"] = "x" * (wr.MAX_WIDGET_BYTES + 1)
    assert "WIDGET_SIZE_EXCEEDED" in codes(wr.validate_widget_spec_v21(w))


# ── plugin mode (fixture registry; v2 release ships no plugin entry yet) ─────
@pytest.fixture
def plugin_registry(tmp_path, monkeypatch):
    with open(wr.REGISTRY_RELEASE_FILES[V2]) as f:
        reg = json.load(f)
    e = next(x for x in reg["entries"] if x["widget_type"] == FLOW)
    e["renderer"] = "plugin"
    e["allowed_chart_kinds"] = []
    e["allowed_renderer_adapters"] = []
    e["plugin"] = {
        "plugin_id": "demo.plugin", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "a" * 64,
        "host_api_version": "1", "module_key": "demo/plugin",
        "config_schema": {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}, "additionalProperties": False},
        "accepts_chart_spec": False, "capabilities": {"data": [], "interactions": []},
    }
    p = tmp_path / "reg.v2.json"
    p.write_text(json.dumps(reg))
    monkeypatch.setitem(wr.REGISTRY_RELEASE_FILES, V2, str(p))
    return reg


def _plugin_widget():
    w = _widget()
    w.pop("chart_spec"); w.pop("renderer_adapter")
    w["render_mode"] = "plugin"
    pin = {"plugin_id": "demo.plugin", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "a" * 64, "host_api_version": "1"}
    w["plugin"] = dict(pin, config={"n": 3})
    w["dependency_pins"]["plugin"] = dict(pin)
    return w


def test_plugin_positive(plugin_registry):
    res = wr.validate_widget_spec_v21(_plugin_widget())
    assert res["valid"], res["errors"]


def test_plugin_neg_digest(plugin_registry):
    w = _plugin_widget(); w["plugin"]["artifact_digest"] = "sha256:" + "b" * 64; w["dependency_pins"]["plugin"]["artifact_digest"] = w["plugin"]["artifact_digest"]
    assert "PLUGIN_DIGEST_MISMATCH" in codes(wr.validate_widget_spec_v21(w))


def test_plugin_neg_missing_digest(plugin_registry):
    w = _plugin_widget(); del w["plugin"]["artifact_digest"]
    assert "SCHEMA_REQUIRED" in codes(wr.validate_widget_spec_v21(w))


def test_plugin_neg_bad_config(plugin_registry):
    w = _plugin_widget(); w["plugin"]["config"] = {"n": "x"}
    assert "PLUGIN_CONFIG_INVALID" in codes(wr.validate_widget_spec_v21(w))


def test_plugin_neg_chart_spec_not_declared(plugin_registry):
    w = _plugin_widget(); w["chart_spec"] = _chart()
    assert "PLUGIN_CHART_SPEC_NOT_DECLARED" in codes(wr.validate_widget_spec_v21(w))


# ── v1 / v2.0 readers preserved ────────────────────────────────────────────
def test_v1_registry_and_v20_reader_preserved():
    entries, checksum = wr.load_registry("widget_registry.v1")
    assert len(entries) == 42 and checksum.startswith("sha256:")
    assert checksum == "sha256:" + wr._validate_widget_spec({})["schema_hash"]
    e = entries[FLOW]
    legacy = {
        "spec_version": "2.0", "widget_id": "w", "widget_type": FLOW, "data_source_id": e["allowed_data_sources"][0],
        "chart_spec": {"spec_version": "1.0", "kind": e["allowed_chart_kinds"][0], "encodings": {}},
        "interactions": [], "sensitivity": e["sensitivity"], "query": {"filters": {}},
    }
    assert wr.validate_widget_spec_any(legacy)["valid"] is True
    assert wr._validate_widget_spec(legacy)["registry_version"] == "widget_registry.v1"


def test_load_registry_unknown_version_raises():
    with pytest.raises(KeyError):
        wr.load_registry("latest")


# ── registry v2 integrity + CI drift ───────────────────────────────────────
def test_registry_v2_carries_all_v1_types_and_validates_schema():
    v1, _ = wr.load_registry("widget_registry.v1")
    v2, _ = wr.load_registry(V2)
    assert set(v2) == set(v1) and len(v2) == 42  # immutable v2: original 42 entries, no factor_series
    v3, _ = wr.load_registry(V3)
    assert set(v3) == set(v2) | {"factor_series"} and len(v3) == 43
    assert wr.check_registry_drift() == []


def test_release_manifest_checksums_match_file_bytes():
    with open(wr._RELEASE_MANIFEST_PATH) as f:
        manifest = json.load(f)
    for rel in manifest["releases"]:
        path = os.path.join(wr._SPECS_DIR, rel["file"])
        assert rel["sha256"] == "sha256:" + hashlib.sha256(open(path, "rb").read()).hexdigest()


def test_drift_detected_on_tampered_registry(tmp_path, monkeypatch):
    p = tmp_path / "v2.json"
    p.write_text(open(wr.REGISTRY_RELEASE_FILES[V2]).read().replace("\"created_at\"", "\"created_at\"  ", 1))
    monkeypatch.setitem(wr.REGISTRY_RELEASE_FILES, V2, str(p))
    assert any("checksum drift" in x for x in wr.check_registry_drift())


def test_schema_files_are_closed_and_have_frozen_ids():
    ids = {"chart_v2": "https://pantheon/agora/chart_spec/v2", "widget_v2_1": "https://pantheon/agora/widget_spec/v2_1", "registry_v2": "https://pantheon/agora/widget_registry/v2"}
    for key, i in ids.items():
        s = wr._schema(key)
        assert s["$id"] == i and s["additionalProperties"] is False


def test_schema_drift_guard_pins_checksums():
    # Update these digests deliberately when a schema is intentionally changed.
    expected = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures_agora_schema_checksums.json")))
    actual = {k: hashlib.sha256(open(p, "rb").read()).hexdigest() for k, p in wr._SCHEMA_FILES.items()}
    assert actual == expected


# ── review-round hardening negatives ───────────────────────────────────────
def test_chart_neg_selection_requires_all_fields_encoded():
    c = _chart(); c["selections"][0]["fields"] = ["trade_date", "not_encoded"]
    assert "SELECTION_FIELD_UNKNOWN" in {e["code"] for e in wr.validate_chart_spec_v2(c)}


def test_widget_neg_chart_interaction_not_allowed():
    w = _widget(); w["chart_spec"]["interactions"] = [{"kind": "send_to_shadow", "args": {}}]
    assert "INTERACTION_NOT_ALLOWED" in codes(wr.validate_widget_spec_v21(w))


def test_chart_neg_forbidden_interaction_with_entry():
    entry = wr.load_registry(V2)[0][FLOW]
    c = _chart(); c["interactions"] = [{"kind": "place_order", "args": {}}]
    assert any(e["code"] in ("INTERACTION_FORBIDDEN", "SCHEMA_INVALID") for e in wr.validate_chart_spec_v2(c, entry))


def test_widget_neg_adapter_on_registry_v1():
    w = _widget("widget_registry.v1"); w["renderer_adapter"] = "vega_lite"
    w["dependency_pins"]["vega"] = {"vega_lite": "5", "vega": "5", "vega_interpreter": "1"}
    assert "ADAPTER_NOT_ALLOWED" in codes(wr.validate_widget_spec_v21(w))


@pytest.mark.parametrize("key", ["tenant_id", "user_id", "role", "authority", "grant", "token"])
def test_widget_neg_fabricated_authority_in_query_filters(key):
    w = _widget(); w["query"]["filters"] = {key: "x"}
    assert "FABRICATED_AUTHORITY" in codes(wr.validate_widget_spec_v21(w))


def test_widget_neg_raw_url_and_expression_in_query_filters():
    w = _widget(); w["query"]["filters"] = {"a": "https://evil.example/x"}
    assert "CHART_FORBIDDEN_EXPRESSION" in codes(wr.validate_widget_spec_v21(w))
    w["query"]["filters"] = {"a": "datum.x > 1"}
    assert "CHART_FORBIDDEN_EXPRESSION" in codes(wr.validate_widget_spec_v21(w))


def test_plugin_neg_config_authority_and_url(plugin_registry):
    w = _plugin_widget(); w["plugin"]["config"] = {"n": 3, "tenant_id": "t", "u": "https://x"}
    c = codes(wr.validate_widget_spec_v21(w))
    assert "FABRICATED_AUTHORITY" in c and "CHART_FORBIDDEN_EXPRESSION" in c


def test_plugin_accepting_chart_spec_still_validates_chart(plugin_registry):
    reg = plugin_registry
    # re-point registry to a copy that accepts chart_spec
    e = next(x for x in reg["entries"] if x["widget_type"] == FLOW)
    e["plugin"]["accepts_chart_spec"] = True
    e["allowed_chart_kinds"] = ["line", "area"]
    with open(wr.REGISTRY_RELEASE_FILES[V2], "w") as f:
        json.dump(reg, f)
    w = _plugin_widget(); w["chart_spec"] = _chart()
    w["chart_spec"]["chart"]["children"][0]["encodings"]["y"]["field"] = "secret_col"
    assert "FIELD_NOT_REGISTERED" in codes(wr.validate_widget_spec_v21(w))


def _raw_v2():
    with open(wr.REGISTRY_RELEASE_FILES[V2]) as f:
        return json.load(f)


def _schema_codes(raw):
    return [e for e in wr._schema_errors("registry_v2", raw)]


def test_registry2_neg_plugin_required_iff_plugin_renderer():
    raw = _raw_v2(); raw["entries"][0]["renderer"] = "plugin"
    assert _schema_codes(raw)
    raw = _raw_v2(); raw["entries"][0]["plugin"] = {"plugin_id": "a.b", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "a" * 64, "host_api_version": "1", "module_key": "a/b", "config_schema": {}, "accepts_chart_spec": False, "capabilities": {"data": [], "interactions": []}}
    assert _schema_codes(raw)


def test_registry2_neg_plugin_without_chart_spec_must_have_no_chart_kinds():
    raw = _raw_v2(); e = raw["entries"][0]
    e["renderer"] = "plugin"; e["allowed_chart_kinds"] = ["line"]
    e["plugin"] = {"plugin_id": "a.b", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "a" * 64, "host_api_version": "1", "module_key": "a/b", "config_schema": {}, "accepts_chart_spec": False, "capabilities": {"data": [], "interactions": []}}
    assert _schema_codes(raw)
    e["allowed_chart_kinds"] = []
    assert _schema_codes(raw) == []


def test_registry2_neg_phase_restricted_to_v1_enum():
    raw = _raw_v2(); raw["entries"][0]["phase"] = "made_up_phase"
    assert _schema_codes(raw)


def test_registry2_neg_drift_checks_enforce_invariants(tmp_path, monkeypatch):
    raw = _raw_v2(); raw["entries"][0]["phase"] = "made_up_phase"
    p = tmp_path / "v2.json"; p.write_text(json.dumps(raw))
    monkeypatch.setitem(wr.REGISTRY_RELEASE_FILES, V2, str(p))
    assert any("phase" in x for x in wr.check_registry_drift())


def test_widget_spec_21_cannot_pin_registry_v3_factor_series():
    entries, checksum = wr.load_registry(V3)
    e = entries["factor_series"]
    w = {
        "spec_version": "2.1", "widget_id": "w-fs", "widget_type": "factor_series", "title": "factor",
        "data_source_id": e["allowed_data_sources"][0], "query": {"filters": {}, "limit": 100},
        "registry_version": V3, "registry_checksum": checksum, "render_mode": "chart_spec",
        "chart_spec": {"spec_version": "2.0", "chart": {"node_type": "leaf", "node_id": "root", "kind": "line", "encodings": {
            "x": {"field": "timestamp", "type": "temporal"}, "y": {"field": "value", "type": "quantitative"}}}},
        "renderer_adapter": "echarts",
        "dependency_pins": {"registry": {"version": V3, "checksum": checksum}},
        "interactions": [], "sensitivity": e["sensitivity"], "can_export": False, "version": 1,
        "created_at": "2026-12-08T00:00:00Z",
    }
    # Published WidgetSpec 2.1 keeps its v1|v2 registry enum; v3 pins belong to WidgetSpec 2.2.
    res = wr.validate_widget_spec_v21(w)
    assert not res["valid"] and any(x["path"] == "registry_version" for x in res["errors"])


# ── WidgetSpec 2.2 / ChartSpec 2.1 through the real dispatcher (SPEC-CONSUMER) ──
def _chart21():
    c = _chart(); c["spec_version"] = "2.1"
    c["interactions"] = [{"kind": "cross_highlight", "params": {"group_id": "g1"}}]
    return c


def _widget22(reg=V3):
    w = _widget(reg)
    w.update(spec_version="2.2", chart_spec=_chart21(),
             query={"strategy_id": "strat-1", "limit": 100},
             interactions=[{"kind": "cross_highlight", "params": {"group_id": "g1"}}])
    return w


def test_widget22_chart21_valid_through_dispatcher_on_v3_and_v4():
    for reg in (V3, "widget_registry.v4"):
        res = wr.validate_widget_spec_any(_widget22(reg))
        assert res["valid"], (reg, res["errors"])
        assert res["registry_version"] == reg


def test_widget22_requires_chart21_and_widget21_requires_chart20():
    w = _widget22(); w["chart_spec"] = _chart()  # ChartSpec 2.0 inside 2.2
    assert "CHART_VERSION_MISMATCH" in codes(wr.validate_widget_spec_any(w))
    w = _widget(); w["chart_spec"] = _chart21()  # ChartSpec 2.1 inside 2.1 (legacy reader unchanged)
    assert codes(wr.validate_widget_spec_any(w)) == {"SPEC_VERSION_UNSUPPORTED"}


def test_widget22_negatives_refused():
    def bad(mutate):
        w = _widget22(); mutate(w)
        res = wr.validate_widget_spec_any(w)
        assert not res["valid"]
        return codes(res)
    assert "REGISTRY_VERSION_UNSUPPORTED" in bad(lambda w: w.update(registry_version="latest"))
    assert "REGISTRY_VERSION_UNSUPPORTED" in bad(lambda w: w.update(registry_version="widget_registry.v*"))
    assert "REGISTRY_VERSION_UNSUPPORTED" in bad(lambda w: w.update(registry_version="widget_registry.v99"))
    assert "REGISTRY_CHECKSUM_MISMATCH" in bad(lambda w: w.update(registry_checksum="sha256:" + "0" * 64))
    assert "PIN_MISMATCH" in bad(lambda w: w["dependency_pins"]["registry"].update(version=V2))
    assert "RENDERER_MISMATCH" in bad(lambda w: w.update(render_mode="builtin"))
    assert "SCHEMA_INVALID" in bad(lambda w: w.update(renderer_adapter="recharts"))
    assert bad(lambda w: w.update(query={"filters": {}, "limit": 10}))  # 2.0 query shape is not a Data V2 query


def test_widget22_vega_pins_must_be_exact_and_match_adapter():
    good = {"vega_lite": "5.21.0", "vega": "5.30.0", "vega_interpreter": "1.1.1"}

    def run(adapter, vega):
        w = _widget22("widget_registry.v4")
        w["renderer_adapter"] = adapter
        if vega is not None:
            w["dependency_pins"]["vega"] = vega
        return wr.validate_widget_spec_any(w)

    assert run("vega_lite", good)["valid"], run("vega_lite", good)["errors"]
    for bad in ({**good, "vega_lite": "latest"}, {**good, "vega_lite": "*"}, {**good, "vega_lite": "5.*"},
                {"vega_lite": "5.21.0", "vega": "5.30.0"}, "5.21.0"):
        res = run("vega_lite", bad)
        assert not res["valid"], bad  # refused by schema or by the exact-pin dispatch check
    res = run("echarts", good)  # Vega pins under a non-Vega adapter
    assert not res["valid"] and "PIN_MISMATCH" in codes(res)


def test_widget22_source_query_and_factor_digest_must_match():
    factor = {"rule_ref": "r1", "rule_digest": "d" * 64, "dataset_ref": "ds", "instrument": "2330",
              "evaluator_semantics_version": "factor_rule_eval.v2", "frequency": "1d",
              "window": {"start": "2026-01-01T00:00:00Z", "end": "2026-02-01T00:00:00Z"}}
    assert "SCHEMA_INVALID" in codes(wr.validate_widget_spec_any({**_widget22(), "query": factor}))
    w = {**_widget22(), "widget_type": "factor_series", "data_source_id": "agora.factor.series"}
    assert "SCHEMA_INVALID" in codes(wr.validate_widget_spec_any(w))  # trading query on the factor source
    for digest in ("latest", "*", "d" * 8):
        res = wr.validate_widget_spec_any({**w, "query": {**factor, "rule_digest": digest}})
        assert "PIN_MISMATCH" in codes(res), digest
    for spec in ("2.0", "2.1", "2.2"):  # unhashable registry_version is refused, not a TypeError
        res = wr.validate_widget_spec_any({**_widget22(), "spec_version": spec, "registry_version": [V3]})
        assert not res["valid"], spec

