"""Agora widget registry and chart grammar validator.

Extracted from dashboard router to support trading-room workspace validation
independently of deleted dashboard routes.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

# ── Widget registry ──────────────────────────────────────────────────────────
# R6: no single-version globals; every validation resolves a pinned release via load_registry(version).

LEGACY_VALIDATION_REGISTRY_VERSION = "widget_registry.v1"

_SENSITIVITY_RANK: Dict[str, int] = {
    "public_market": 0,
    "user_private": 1,
    "broker_sensitive": 2,
    "restricted": 3,
}

_V1_PHASES = frozenset({"any", "candidate_review", "monitoring", "position_monitoring", "post_trade_review"})

_FORBIDDEN_INTERACTIONS = frozenset({
    "place_order",
    "enable_live",
    "change_capital_binding",
    "invoke_broker",
    "write_runtime_binding",
    "open_management_route",
})

_VALID_LAYOUT_OPS = frozenset({
    "move_widget",
    "resize_widget",
    "remove_widget",
    "add_registered_widget",
    "replace_chart_spec",
    "update_widget_query",
})


def _pinned_registry(registry_version: str) -> Tuple[Dict[str, Any], str]:
    """(entries, bare-hex schema hash) of an exact pinned release; KeyError if unknown."""
    entries, checksum = load_registry(registry_version)
    return entries, checksum.split(":", 1)[-1]


def _validate_widget_spec(widget: dict, registry_version: str = LEGACY_VALIDATION_REGISTRY_VERSION) -> dict:
    """Validate a WidgetSpec v2 payload per A3 §7 rules."""
    errors: List[dict] = []
    warnings: List[dict] = []

    widget_type = widget.get("widget_type", "")
    registry, schema_hash = _pinned_registry(registry_version)
    entry = registry.get(widget_type)

    # Rule 1: widgetType exists and status active
    if not entry:
        errors.append({
            "code": "WIDGET_TYPE_NOT_FOUND",
            "path": "widget_type",
            "message": f"Widget type '{widget_type}' not found in {registry_version}",
        })
        return {
            "valid": False,
            "errors": errors,
            "warnings": warnings,
            "registry_version": registry_version,
            "schema_hash": schema_hash,
        }

    if entry.get("status") != "active":
        errors.append({
            "code": "WIDGET_TYPE_NOT_ACTIVE",
            "path": "widget_type",
            "message": f"Widget type '{widget_type}' status is '{entry.get('status')}'; must be 'active'",
        })

    chart_spec = widget.get("chart_spec") or {}
    chart_kind = chart_spec.get("kind")
    allowed_chart_kinds: List[str] = entry.get("allowed_chart_kinds", [])

    # Rule 2: chartSpec.kind in entry allowlist
    if chart_kind and allowed_chart_kinds and chart_kind not in allowed_chart_kinds:
        errors.append({
            "code": "CHART_KIND_NOT_ALLOWED",
            "path": "chart_spec.kind",
            "message": f"Chart kind '{chart_kind}' not allowed; allowed: {allowed_chart_kinds}",
        })

    # Rule 3: dataSource in entry allowlist
    data_source_id = widget.get("data_source_id", "")
    allowed_data_sources: List[str] = entry.get("allowed_data_sources", [])
    if data_source_id not in allowed_data_sources:
        errors.append({
            "code": "DATA_SOURCE_NOT_ALLOWED",
            "path": "data_source_id",
            "message": f"Data source '{data_source_id}' not allowed; allowed: {allowed_data_sources}",
        })

    # Rule 5: transforms all in allowlist
    allowed_transforms = set(entry.get("allowed_transforms", []))
    for t in (chart_spec.get("transforms") or []):
        t_type = t.get("type", "")
        if t_type and allowed_transforms and t_type not in allowed_transforms:
            errors.append({
                "code": "TRANSFORM_NOT_ALLOWED",
                "path": "chart_spec.transforms",
                "message": f"Transform '{t_type}' not in allowed transforms",
            })

    # Rule 6: interactions all in allowlist and not forbidden
    allowed_interactions = set(entry.get("allowed_interactions", []))
    for interaction in (widget.get("interactions") or []):
        kind = interaction.get("kind", "")
        if kind in _FORBIDDEN_INTERACTIONS:
            errors.append({
                "code": "INTERACTION_FORBIDDEN",
                "path": "interactions",
                "message": f"Interaction kind '{kind}' is forbidden",
            })
        elif allowed_interactions and kind not in allowed_interactions:
            errors.append({
                "code": "INTERACTION_NOT_ALLOWED",
                "path": "interactions",
                "message": f"Interaction kind '{kind}' not in allowed interactions",
            })

    click_action = chart_spec.get("click_action") or {}
    if click_action:
        kind = click_action.get("kind", "")
        if kind in _FORBIDDEN_INTERACTIONS:
            errors.append({
                "code": "INTERACTION_FORBIDDEN",
                "path": "chart_spec.click_action.kind",
                "message": f"Click action kind '{kind}' is forbidden",
            })

    # Rule 8: sensitivity not downgraded vs registry minimum
    widget_sensitivity = widget.get("sensitivity", "")
    entry_sensitivity = entry.get("sensitivity", "")
    if _SENSITIVITY_RANK.get(widget_sensitivity, -1) < _SENSITIVITY_RANK.get(entry_sensitivity, 0):
        errors.append({
            "code": "SENSITIVITY_DOWNGRADED",
            "path": "sensitivity",
            "message": (
                f"Widget sensitivity '{widget_sensitivity}' is lower than "
                f"registry minimum '{entry_sensitivity}'"
            ),
        })

    # Rule 9 / Rule 11: query limit and node limits
    query = widget.get("query") or {}
    limit = query.get("limit")
    if limit is not None:
        if limit > 10000:
            errors.append({
                "code": "QUERY_LIMIT_EXCEEDED",
                "path": "query.limit",
                "message": f"query.limit {limit} exceeds maximum 10000",
            })
        if chart_kind in ("network", "sankey") and limit > 500:
            errors.append({
                "code": "NODE_LIMIT_EXCEEDED",
                "path": "query.limit",
                "message": f"network/sankey query.limit {limit} exceeds 500-node maximum",
            })

    # Rule 10: forbidden content in chart_spec.options (JS/HTML injection)
    options_str = json.dumps(chart_spec.get("options") or {})
    for forbidden_pat in ("<script", "javascript:", "data:text/html"):
        if forbidden_pat in options_str.lower():
            errors.append({
                "code": "FORBIDDEN_CONTENT",
                "path": "chart_spec.options",
                "message": f"Forbidden content pattern '{forbidden_pat}' detected in chart_spec.options",
            })
            break

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "registry_version": registry_version,
        "schema_hash": schema_hash,
    }


def _apply_layout_ops(recipe: dict, operations: List[dict]) -> dict:
    """Apply layout-patch operations to a recipe, returning a new copy."""
    recipe = copy.deepcopy(recipe)
    views: List[dict] = recipe.get("views") or []

    for op in operations:
        op_name = op.get("op")
        widget_id = op.get("widget_id")
        payload: dict = op.get("payload") or {}

        if op_name == "move_widget":
            for view in views:
                for placement in (view.get("placements") or []):
                    if placement.get("widget_id") == widget_id:
                        if "x" in payload:
                            placement["x"] = payload["x"]
                        if "y" in payload:
                            placement["y"] = payload["y"]

        elif op_name == "resize_widget":
            for view in views:
                for placement in (view.get("placements") or []):
                    if placement.get("widget_id") == widget_id:
                        if "w" in payload:
                            placement["w"] = payload["w"]
                        if "h" in payload:
                            placement["h"] = payload["h"]

        elif op_name == "remove_widget":
            for view in views:
                view["placements"] = [
                    p for p in (view.get("placements") or [])
                    if p.get("widget_id") != widget_id
                ]
                view["widgets"] = [
                    w for w in (view.get("widgets") or [])
                    if w.get("widget_id") != widget_id
                ]

        elif op_name == "add_registered_widget":
            view_id = payload.get("view_id")
            widget_spec = payload.get("widget_spec") or {}
            placement = payload.get("placement") or {}
            for view in views:
                if view_id is None or view.get("view_id") == view_id:
                    view.setdefault("widgets", []).append(widget_spec)
                    view.setdefault("placements", []).append(placement)
                    break

        elif op_name == "replace_chart_spec":
            new_chart_spec = payload.get("chart_spec") or {}
            for view in views:
                for widget in (view.get("widgets") or []):
                    if widget.get("widget_id") == widget_id:
                        widget["chart_spec"] = new_chart_spec

        elif op_name == "update_widget_query":
            new_query = payload.get("query") or {}
            for view in views:
                for widget in (view.get("widgets") or []):
                    if widget.get("widget_id") == widget_id:
                        widget["query"] = new_query

    recipe["views"] = views
    return recipe


# ── Registry releases (v1 / v2) ─────────────────────────────────────────────
# WP-2: version-aware loader. A record pins its registry release; nothing reads
# "latest". v1 loaders above stay untouched for WidgetSpec 2.0 readers.

_SPECS_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "specs", "agora"))

REGISTRY_RELEASE_FILES: Dict[str, str] = {
    "widget_registry.v1": os.path.join(_SPECS_DIR, "widget_registry.v1.json"),
    "widget_registry.v2": os.path.join(_SPECS_DIR, "widget_registry.v2.json"),
    "widget_registry.v3": os.path.join(_SPECS_DIR, "widget_registry.v3.json"),
    "widget_registry.v4": os.path.join(_SPECS_DIR, "widget_registry.v4.json"),
}
# Registry releases are immutable: each has its own schema; released bytes are never edited.
REGISTRY_SCHEMA_KEY_BY_VERSION: Dict[str, str] = {
    "widget_registry.v2": "registry_v2",
    "widget_registry.v3": "registry_v3",
    "widget_registry.v4": "registry_v4",
}
_REGISTRY_VERSION_RE = re.compile(r"^widget_registry\.v[1-9][0-9]*$")
_REGISTRY_CHECKSUM_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS = "widget_registry.v2"
# Library records that need vega_lite / plugin admission and declare no pin of their own.
RUNTIME_ADAPTER_REGISTRY_VERSION = "widget_registry.v4"
_RELEASE_MANIFEST_PATH = os.path.join(_SPECS_DIR, "widget_registry.release.json")

SUPPORTED_WIDGET_SPEC_VERSIONS = frozenset({"2.0", "2.1"})
SUPPORTED_CHART_SPEC_VERSIONS = frozenset({"1.0", "2.0"})
# Schema-published successors (validated via schema_errors; full semantic validators are consumer-owned).
PUBLISHED_WIDGET_SPEC_VERSIONS = frozenset({"2.0", "2.1", "2.2"})
PUBLISHED_CHART_SPEC_VERSIONS = frozenset({"1.0", "2.0", "2.1"})

MAX_CHART_DEPTH = 4
MAX_CHART_LEAVES = 8
MAX_WIDGET_BYTES = 128 * 1024

_SCHEMA_FILES = {
    "chart_v2": os.path.join(_SPECS_DIR, "v3_1", "chart_spec_v2.schema.json"),
    "widget_v2_1": os.path.join(_SPECS_DIR, "v3_1", "widget_spec_v2_1.schema.json"),
    "registry_v2": os.path.join(_SPECS_DIR, "v3_1", "widget_registry_v2.schema.json"),
}
# Successor schemas published by the v2.3 bundles (v1_16, v1_17); the pinned-checksum
# fixture for the original three members above is intentionally untouched.
_SUCCESSOR_SCHEMA_FILES = {
    "registry_v3": os.path.join(_SPECS_DIR, "v3_1", "widget_registry_v3.schema.json"),
    "chart_v2_1": os.path.join(_SPECS_DIR, "v3_1", "chart_spec_v2_1.schema.json"),
    "widget_v2_2": os.path.join(_SPECS_DIR, "v3_1", "widget_spec_v2_2.schema.json"),
    "data_v2": os.path.join(_SPECS_DIR, "v3_1", "data_v2.schema.json"),
    "plugin_v1": os.path.join(_SPECS_DIR, "v3_1", "plugin_v1.schema.json"),
    "library_v1_1": os.path.join(_SPECS_DIR, "v3_1", "agora_library_v1_1.schema.json"),
    "registry_v4": os.path.join(_SPECS_DIR, "v3_1", "widget_registry_v4.schema.json"),
}


def registry_file_checksum(version: str) -> str:
    """``sha256:<hex>`` of the exact bytes of the pinned release file."""
    path = REGISTRY_RELEASE_FILES.get(version)
    if path is None:
        raise KeyError(version)
    with open(path, "rb") as f:
        return "sha256:" + hashlib.sha256(f.read()).hexdigest()


def load_registry(version: str) -> Tuple[Dict[str, Any], str]:
    """Load exactly the pinned release. Returns (entries by widget_type, checksum).

    Raises KeyError for an unknown version (never falls back to latest).
    """
    path = REGISTRY_RELEASE_FILES.get(version)
    if path is None:
        raise KeyError(version)
    with open(path, "rb") as f:
        raw = f.read()
    data = json.loads(raw.decode("utf-8"))
    entries = {e["widget_type"]: e for e in data.get("entries", [])}
    return entries, "sha256:" + hashlib.sha256(raw).hexdigest()


class RegistryPinError(Exception):
    """A (registry_version, registry_checksum) pin did not resolve to exact released bytes."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def resolve_registry_pin(version: Any, checksum: Any) -> Tuple[Dict[str, Any], str]:
    """Resolve a prefixed exact-byte pin against the supported release manifest.

    Re-validates canonical ``sha256:`` + SHA-256(exact released file bytes) for any
    retained release (v1/v2/v3). Unknown versions never fall back to latest.
    """
    if not isinstance(version, str) or not _REGISTRY_VERSION_RE.match(version) or version not in REGISTRY_RELEASE_FILES:
        raise RegistryPinError("REGISTRY_VERSION_UNSUPPORTED", f"unsupported registry_version {version!r}")
    if not isinstance(checksum, str) or not _REGISTRY_CHECKSUM_RE.match(checksum):
        raise RegistryPinError("REGISTRY_CHECKSUM_MALFORMED", "registry_checksum must match ^sha256:[a-f0-9]{64}$")
    entries, actual = load_registry(version)
    if actual != checksum:
        raise RegistryPinError("REGISTRY_CHECKSUM_MISMATCH", f"{version} pin {checksum} != released bytes {actual}")
    return entries, actual


_schema_cache: Dict[str, Any] = {}


def _schema(key: str) -> dict:
    if key not in _schema_cache:
        with open(_SCHEMA_FILES.get(key) or _SUCCESSOR_SCHEMA_FILES[key]) as f:
            _schema_cache[key] = json.load(f)
    return _schema_cache[key]


def _rewrite_refs(node: Any, mapping) -> Any:
    if isinstance(node, dict):
        return {k: (mapping(v) if k == "$ref" and isinstance(v, str) else _rewrite_refs(v, mapping)) for k, v in node.items()}
    if isinstance(node, list):
        return [_rewrite_refs(v, mapping) for v in node]
    return node


_BUNDLE_REFS = {
    "widget_v2_1": {"chart_spec_v2.schema.json": "chart_v2"},
    "widget_v2_2": {"chart_spec_v2_1.schema.json": "chart_v2_1", "data_v2.schema.json": "data_v2"},
}


def _bundled_schema(key: str) -> dict:
    """Return a self-contained schema (cross-file refs inlined) so validation
    does not depend on any jsonschema ref-resolver implementation."""
    root = _schema(key)
    refs = _BUNDLE_REFS.get(key)
    if not refs:
        return root
    extra_defs: Dict[str, Any] = {}
    mapping_prefix: Dict[str, str] = {}
    for fname, skey in refs.items():
        sub = _schema(skey)
        pre = skey + "__"
        mapping_prefix[fname] = pre
        local = lambda r, pre=pre: "#/definitions/" + pre + r.split("/")[-1]
        for k, v in sub.get("definitions", {}).items():
            extra_defs[pre + k] = _rewrite_refs(v, local)
        sub_root = {k: v for k, v in sub.items() if k not in ("definitions", "$id", "$schema")}
        extra_defs[pre + "root"] = _rewrite_refs(sub_root, local)

    def widget_map(r: str) -> str:
        for fname, pre in mapping_prefix.items():
            if r == fname:
                return "#/definitions/" + pre + "root"
            if r.startswith(fname + "#/definitions/"):
                return "#/definitions/" + pre + r.split("/")[-1]
        return r

    out = _rewrite_refs(root, widget_map)
    out["definitions"] = {**out.get("definitions", {}), **extra_defs}
    return out


_validator_cache: Dict[str, Any] = {}


def _schema_validator(key: str):
    import jsonschema

    if key not in _validator_cache:
        _validator_cache[key] = jsonschema.Draft7Validator(_bundled_schema(key))
    return _validator_cache[key]


def _err(code: str, path: str, message: str) -> dict:
    return {"code": code, "path": path, "message": message}


def _schema_errors(key: str, instance: Any) -> List[dict]:
    out: List[dict] = []
    from jsonschema.exceptions import best_match

    def _unwrap(err):
        # oneOf/anyOf wrap the real cause; descend into the branch whose
        # discriminator (node_type / kind) matched, else the most relevant error.
        while err.validator in ("oneOf", "anyOf") and err.context:
            by_branch: Dict[Any, list] = {}
            for c in err.context:
                by_branch.setdefault(c.schema_path[0], []).append(c)
            viable = [
                errs for errs in by_branch.values()
                if not any(c.validator in ("const", "enum") and list(c.absolute_path)[-1:] in (["node_type"], ["kind"]) for c in errs)
            ]
            pool = [c for errs in (viable or by_branch.values()) for c in errs]
            err = best_match(pool) or err
        return err

    for e in sorted((_unwrap(x) for x in _schema_validator(key).iter_errors(instance)), key=lambda x: list(map(str, x.absolute_path))):
        path = ".".join(str(p) for p in e.absolute_path)
        if e.validator == "additionalProperties":
            code = "SCHEMA_ADDITIONAL_PROPERTY"
        elif e.validator == "required":
            code = "SCHEMA_REQUIRED"
        else:
            code = "SCHEMA_INVALID"
        out.append(_err(code, path, e.message[:300]))
    return out


_FORBIDDEN_STRING_PATTERNS = ("http://", "https://", "<script", "javascript:", "data:text/html", "datum.", "function(", "=>")
_FORBIDDEN_AUTHORITY_KEYS = frozenset({"tenant_id", "user_id", "account_id", "role", "roles", "authority", "grant", "grants", "token", "access_token", "scope", "permissions", "actor", "principal", "session_id"})
_FORBIDDEN_KEYS = frozenset({"expr", "expression", "callback", "formatter", "signal", "signals", "on", "$schema", "usermeta"})


def _scan_forbidden(node: Any, path: str, out: List[dict]) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if k in _FORBIDDEN_KEYS and path != "":
                out.append(_err("CHART_FORBIDDEN_EXPRESSION", f"{path}.{k}", f"forbidden key '{k}'"))
            if isinstance(k, str) and k.lower() in _FORBIDDEN_AUTHORITY_KEYS:
                out.append(_err("FABRICATED_AUTHORITY", f"{path}.{k}" if path else k, f"fabricated authority key '{k}'"))
            _scan_forbidden(v, f"{path}.{k}" if path else k, out)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _scan_forbidden(v, f"{path}[{i}]", out)
    elif isinstance(node, str):
        low = node.lower()
        for pat in _FORBIDDEN_STRING_PATTERNS:
            if pat in low:
                out.append(_err("CHART_FORBIDDEN_EXPRESSION", path, f"forbidden content '{pat}'"))
                break


def _walk_chart(node: dict, depth: int, ids: List[str], leaves: List[dict], max_depth: List[int]) -> None:
    if not isinstance(node, dict):
        return
    max_depth[0] = max(max_depth[0], depth)
    if isinstance(node.get("node_id"), str):
        ids.append(node["node_id"])
    nt = node.get("node_type")
    if nt == "leaf":
        leaves.append(node)
    elif nt == "facet":
        _walk_chart(node.get("child"), depth + 1, ids, leaves, max_depth)
    elif nt in ("layer", "concat"):
        for c in node.get("children") or []:
            _walk_chart(c, depth + 1, ids, leaves, max_depth)


def _leaf_fields(leaf: dict) -> set:
    return {enc.get("field") for enc in (leaf.get("encodings") or {}).values() if isinstance(enc, dict)}


def validate_chart_spec_v2(chart_spec: Any, entry: Optional[dict] = None, *, version: str = "2.0") -> List[dict]:
    """Validate a ChartSpec 2.0 (or, with ``version``, 2.1) document; optionally against a registry entry.

    2.1 shares 2.0 composition/selection semantics and differs only in its schema.
    """
    if not isinstance(chart_spec, dict):
        return [_err("SCHEMA_INVALID", "chart_spec", "chart_spec must be an object")]
    ver = chart_spec.get("spec_version")
    if not isinstance(ver, str):
        return [_err("SPEC_VERSION_UNSUPPORTED", "chart_spec.spec_version", "chart spec_version must be a string")]
    if ver not in SUPPORTED_CHART_SPEC_VERSIONS and ver != version:
        return [_err("SPEC_VERSION_UNSUPPORTED", "chart_spec.spec_version", f"unsupported chart spec_version {ver!r}")]
    if ver != version:
        return [_err("CHART_VERSION_MISMATCH", "chart_spec.spec_version", f"expected ChartSpec {version}, got {ver!r}; migrate first")]
    errors = _schema_errors("chart_v2_1" if version == "2.1" else "chart_v2", chart_spec)
    _scan_forbidden(chart_spec, "", errors)
    if errors:
        return errors

    ids: List[str] = []
    leaves: List[dict] = []
    max_depth = [0]
    _walk_chart(chart_spec["chart"], 1, ids, leaves, max_depth)
    if max_depth[0] > MAX_CHART_DEPTH:
        errors.append(_err("CHART_DEPTH_EXCEEDED", "chart", f"depth {max_depth[0]} exceeds {MAX_CHART_DEPTH}"))
    if len(leaves) > MAX_CHART_LEAVES:
        errors.append(_err("CHART_LEAF_LIMIT_EXCEEDED", "chart", f"{len(leaves)} leaves exceeds {MAX_CHART_LEAVES}"))
    if len(set(ids)) != len(ids):
        errors.append(_err("CHART_NODE_ID_DUPLICATE", "chart", "node_id values must be unique"))

    all_fields = set().union(*[_leaf_fields(l) for l in leaves]) if leaves else set()
    for i, sel in enumerate(chart_spec.get("selections") or []):
        if not set(sel["fields"]) <= all_fields:
            errors.append(_err("SELECTION_FIELD_UNKNOWN", f"selections[{i}].fields", "selection fields are not encoded by any leaf"))

    if entry is not None:
        allowed_int = set(entry.get("allowed_interactions") or [])
        for i, it in enumerate(chart_spec.get("interactions") or []):
            kind = it.get("kind", "") if isinstance(it, dict) else ""
            if kind in _FORBIDDEN_INTERACTIONS:
                errors.append(_err("INTERACTION_FORBIDDEN", f"chart_spec.interactions[{i}]", f"Interaction kind '{kind}' is forbidden"))
            elif kind not in allowed_int:
                errors.append(_err("INTERACTION_NOT_ALLOWED", f"chart_spec.interactions[{i}]", f"Interaction kind '{kind}' not allowed"))
        comp = entry.get("allowed_composition") or {}
        kinds = entry.get("allowed_chart_kinds") or []
        allowed_ops = set(entry.get("allowed_transforms") or [])
        allowed_fields = set(entry.get("required_fields") or []) | set(entry.get("optional_fields") or [])
        used: set = set()

        def visit(n: dict) -> None:
            nt = n.get("node_type")
            if nt in ("layer", "facet", "concat") and not comp.get(nt):
                errors.append(_err("COMPOSITION_NOT_ALLOWED", f"chart.{n.get('node_id')}", f"composition '{nt}' not allowed for this widget"))
            if nt == "facet":
                used.add(n["facet"]["field"])
                visit(n["child"])
            elif nt in ("layer", "concat"):
                for c in n["children"]:
                    visit(c)
            elif nt == "leaf":
                if kinds and n["kind"] not in kinds:
                    errors.append(_err("CHART_KIND_NOT_ALLOWED", f"chart.{n['node_id']}.kind", f"kind '{n['kind']}' not allowed; allowed: {kinds}"))
                for t in n.get("transforms") or []:
                    if allowed_ops and t["type"] not in allowed_ops:
                        errors.append(_err("TRANSFORM_NOT_ALLOWED", f"chart.{n['node_id']}.transforms", f"transform '{t['type']}' not allowed"))
                used.update(_leaf_fields(n))

        visit(chart_spec["chart"])
        if allowed_fields:
            for f in sorted(used - allowed_fields):
                errors.append(_err("FIELD_NOT_REGISTERED", "chart", f"field '{f}' is not in the registry entry's fields"))
        allowed_sel = entry.get("allowed_selections") or []
        for i, sel in enumerate(chart_spec.get("selections") or []):
            if not any(a["type"] == sel["type"] and sel["resolve"] in a["resolve"] and set(sel["fields"]) <= set(a["fields"]) for a in allowed_sel):
                errors.append(_err("SELECTION_NOT_ALLOWED", f"selections[{i}]", "selection not allowed by registry entry"))
    return errors


_PLUGIN_PIN_KEYS = ("plugin_id", "plugin_version", "artifact_digest", "host_api_version")


def plugin_pin_errors(plugin: Any, desc: Any) -> List[dict]:
    """Errors unless ``plugin`` is exactly one approved release of the registry descriptor.

    A descriptor without ``approved_versions`` approves only its own top-level pin.
    """
    if not isinstance(desc, dict):
        return [_err("PLUGIN_NOT_REGISTERED", "plugin", "registry entry has no plugin descriptor")]
    if not isinstance(plugin, dict):
        return [_err("SCHEMA_REQUIRED", "plugin", "plugin pin is required")]
    extra = set(plugin) - set(_PLUGIN_PIN_KEYS) - {"config"}
    if extra:
        return [_err("SCHEMA_ADDITIONAL_PROPERTY", "plugin", f"unsupported plugin fields {sorted(extra)}")]
    releases = [desc, *(desc.get("approved_versions") or [])]
    release = next((r for r in releases if r.get("plugin_version") == plugin.get("plugin_version")), None)
    errors: List[dict] = []
    if plugin.get("plugin_id") != desc.get("plugin_id"):
        errors.append(_err("PLUGIN_PIN_MISMATCH", "plugin.plugin_id", "plugin_id differs from registry release"))
    if release is None:
        errors.append(_err("PLUGIN_PIN_MISMATCH", "plugin.plugin_version", "plugin_version is not approved by registry release"))
        return errors
    if plugin.get("host_api_version") != release.get("host_api_version"):
        errors.append(_err("PLUGIN_PIN_MISMATCH", "plugin.host_api_version", "host_api_version differs from registry release"))
    if plugin.get("artifact_digest") != release.get("artifact_digest"):
        errors.append(_err("PLUGIN_DIGEST_MISMATCH", "plugin.artifact_digest", "artifact_digest differs from registry release"))
    config = plugin.get("config", {})
    try:
        import jsonschema

        for e in jsonschema.Draft7Validator(desc["config_schema"]).iter_errors(config):
            errors.append(_err("PLUGIN_CONFIG_INVALID", "plugin.config", e.message[:200]))
    except Exception as exc:  # malformed descriptor must not pass silently
        errors.append(_err("PLUGIN_CONFIG_INVALID", "plugin.config", f"config_schema unusable: {exc}"))
    return errors


def _check_interactions(widget: dict, entry: dict, errors: List[dict]) -> None:
    allowed = set(entry.get("allowed_interactions") or [])
    for i, it in enumerate(widget.get("interactions") or []):
        kind = it.get("kind", "") if isinstance(it, dict) else ""
        if kind in _FORBIDDEN_INTERACTIONS:
            errors.append(_err("INTERACTION_FORBIDDEN", f"interactions[{i}]", f"Interaction kind '{kind}' is forbidden"))
        elif allowed and kind not in allowed:
            errors.append(_err("INTERACTION_NOT_ALLOWED", f"interactions[{i}]", f"Interaction kind '{kind}' not allowed"))


def validate_widget_spec_v21(widget: Any, *, spec_version: str = "2.1") -> dict:
    """Validate a WidgetSpec 2.1 (or, with ``spec_version="2.2"``, 2.2) record against its pinned registry release.

    2.2 shares 2.1 pin/adapter/plugin semantics; it differs in its schema (Data V2 query,
    registry pattern pins) and carries ChartSpec 2.1 instead of 2.0.
    """
    schema_key = "widget_v2_2" if spec_version == "2.2" else "widget_v2_1"
    chart_version = "2.1" if spec_version == "2.2" else "2.0"
    errors: List[dict] = []

    def result(reg_version: Optional[str] = None, checksum: Optional[str] = None) -> dict:
        return {
            "valid": not errors,
            "errors": errors,
            "warnings": [],
            "registry_version": reg_version,
            "schema_hash": checksum,
        }

    if not isinstance(widget, dict):
        errors.append(_err("SCHEMA_INVALID", "", "widget must be an object"))
        return result()
    if widget.get("spec_version") != spec_version:
        errors.append(_err("SPEC_VERSION_UNSUPPORTED", "spec_version", f"unsupported spec_version {widget.get('spec_version')!r}"))
        return result()
    reg_version = widget.get("registry_version")
    if not isinstance(reg_version, str) or reg_version not in REGISTRY_RELEASE_FILES:
        errors.append(_err("REGISTRY_VERSION_UNSUPPORTED", "registry_version", f"unsupported registry_version {reg_version!r}"))
        return result()
    if len(json.dumps(widget, sort_keys=True).encode()) > MAX_WIDGET_BYTES:
        errors.append(_err("WIDGET_SIZE_EXCEEDED", "", f"widget exceeds {MAX_WIDGET_BYTES} bytes"))
        return result(reg_version)

    errors.extend(_schema_errors(schema_key, widget))
    for _k in ("query", "plugin"):
        if isinstance(widget.get(_k), dict):
            _scan_forbidden(widget[_k], _k, errors)
    # Nested chart_spec: report explicit chart errors (version mismatch, forbidden content).
    if "chart_spec" in widget:
        errors = [e for e in errors if not e["path"].startswith("chart_spec")]
        errors.extend(
            {**e, "path": e["path"] if e["path"].startswith("chart_spec") else "chart_spec." + e["path"].lstrip(".")}
            for e in validate_chart_spec_v2(widget["chart_spec"], version=chart_version)
        )
    if errors:
        return result(reg_version)

    entries, checksum = load_registry(reg_version)
    if widget["registry_checksum"] != checksum:
        errors.append(_err("REGISTRY_CHECKSUM_MISMATCH", "registry_checksum", "registry_checksum does not match the pinned release file"))
    pins = widget["dependency_pins"]
    if pins["registry"]["version"] != reg_version or pins["registry"]["checksum"] != widget["registry_checksum"]:
        errors.append(_err("PIN_MISMATCH", "dependency_pins.registry", "dependency_pins.registry must equal registry_version/registry_checksum"))
    if errors:
        return result(reg_version, checksum)

    entry = entries.get(widget["widget_type"])
    if entry is None:
        errors.append(_err("WIDGET_TYPE_NOT_FOUND", "widget_type", f"Widget type '{widget['widget_type']}' not found in {reg_version}"))
        return result(reg_version, checksum)
    if entry.get("status") != "active":
        errors.append(_err("WIDGET_TYPE_NOT_ACTIVE", "widget_type", f"status is '{entry.get('status')}'"))
    if widget["data_source_id"] not in (entry.get("allowed_data_sources") or []):
        errors.append(_err("DATA_SOURCE_NOT_ALLOWED", "data_source_id", f"Data source '{widget['data_source_id']}' not allowed"))
    if _SENSITIVITY_RANK.get(widget["sensitivity"], -1) < _SENSITIVITY_RANK.get(entry.get("sensitivity", ""), 0):
        errors.append(_err("SENSITIVITY_DOWNGRADED", "sensitivity", "sensitivity lower than registry minimum"))
    _check_interactions(widget, entry, errors)
    if spec_version == "2.2":
        # The schema only says "either Data V2 query"; the source decides which one, and factor rules are pinned by digest.
        query = widget["query"]
        factor = widget["data_source_id"] == "agora.factor.series"
        if factor != ("rule_ref" in query):
            errors.append(_err("SCHEMA_INVALID", "query", "query type does not match data_source_id"))
        elif factor and not re.fullmatch(r"[a-f0-9]{64}", query["rule_digest"]):
            errors.append(_err("PIN_MISMATCH", "query.rule_digest", "rule_digest must be an exact 64-hex digest"))

    mode = widget["render_mode"]
    if mode != entry.get("renderer"):
        errors.append(_err("RENDERER_MISMATCH", "render_mode", f"render_mode '{mode}' != registry renderer '{entry.get('renderer')}'"))
        return result(reg_version, checksum)

    adapter = widget.get("renderer_adapter")
    adapters = entry.get("allowed_renderer_adapters")
    if adapter is not None and adapter not in (adapters or []):
        errors.append(_err("ADAPTER_NOT_ALLOWED", "renderer_adapter", f"adapter '{adapter}' not allowed; allowed: {adapters}"))
    if adapter == "vega_lite" and "vega" not in pins:
        errors.append(_err("PIN_MISMATCH", "dependency_pins.vega", "vega_lite adapter requires dependency_pins.vega"))
    if spec_version == "2.2":
        vega = pins.get("vega")
        if adapter == "vega_lite" or vega is not None:
            keys = ("vega_lite", "vega", "vega_interpreter")
            if adapter != "vega_lite":
                errors.append(_err("PIN_MISMATCH", "dependency_pins.vega", "vega pins require renderer_adapter 'vega_lite'"))
            if vega is not None and (
                not isinstance(vega, dict)
                or set(vega) != set(keys)
                or not all(isinstance(vega[k], str) and re.fullmatch(r"\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?", vega[k]) for k in keys)
            ):
                errors.append(_err("PIN_MISMATCH", "dependency_pins.vega", "vega pins must be exact versions for vega_lite, vega and vega_interpreter"))

    desc = entry.get("plugin")
    if mode == "plugin":
        plugin = widget.get("plugin")
        if plugin is None:
            errors.append(_err("SCHEMA_REQUIRED", "plugin", "plugin is required for render_mode 'plugin'"))
        else:
            pin_errors = plugin_pin_errors(plugin, desc)
            errors.extend(pin_errors)
            pin = pins.get("plugin")
            if desc is not None and (pin is None or any(pin.get(k) != plugin.get(k) for k in _PLUGIN_PIN_KEYS)):
                errors.append(_err("PIN_MISMATCH", "dependency_pins.plugin", "dependency_pins.plugin must match plugin"))
        if "chart_spec" in widget:
            if not (desc or {}).get("accepts_chart_spec"):
                errors.append(_err("PLUGIN_CHART_SPEC_NOT_DECLARED", "chart_spec", "plugin does not declare accepts_chart_spec"))
            else:
                errors.extend(validate_chart_spec_v2(widget["chart_spec"], entry, version=chart_version))
    else:
        if "plugin" in widget or "plugin" in pins:
            errors.append(_err("PLUGIN_NOT_ALLOWED", "plugin", "plugin pins only valid for render_mode 'plugin'"))
        if mode == "chart_spec":
            if "chart_spec" not in widget:
                errors.append(_err("SCHEMA_REQUIRED", "chart_spec", "chart_spec is required for render_mode 'chart_spec'"))
            else:
                errors.extend(validate_chart_spec_v2(widget["chart_spec"], entry, version=chart_version))
        elif "chart_spec" in widget:
            errors.append(_err("SCHEMA_ADDITIONAL_PROPERTY", "chart_spec", "chart_spec not allowed for builtin render_mode"))
    return result(reg_version, checksum)


def validate_widget_spec_any(widget: Any) -> dict:
    """Dispatch by spec_version: 2.0 -> legacy validator (unchanged), 2.1 -> new; else explicit rejection."""
    ver = widget.get("spec_version") if isinstance(widget, dict) else None
    if ver == "2.1":
        return validate_widget_spec_v21(widget)
    if ver == "2.2":
        return validate_widget_spec_v21(widget, spec_version="2.2")
    if ver == "2.0" or ver is None:
        spec = widget if isinstance(widget, dict) else {}
        pinned = spec.get("registry_version") or LEGACY_VALIDATION_REGISTRY_VERSION
        if not isinstance(pinned, str) or pinned not in REGISTRY_RELEASE_FILES:
            return {
                "valid": False,
                "errors": [_err("REGISTRY_VERSION_UNKNOWN", "registry_version", f"unknown registry_version {pinned!r}")],
                "warnings": [],
                "registry_version": None,
                "schema_hash": None,
            }
        return _validate_widget_spec(spec, pinned)
    return {
        "valid": False,
        "errors": [_err("SPEC_VERSION_UNSUPPORTED", "spec_version", f"unsupported spec_version {ver!r}")],
        "warnings": [],
        "registry_version": None,
        "schema_hash": None,
    }


# ── Release manifest / drift ────────────────────────────────────────────────

def build_release_manifest() -> dict:
    releases = []
    for ver, path in REGISTRY_RELEASE_FILES.items():
        with open(path) as f:
            created = json.load(f)["created_at"]
        releases.append({
            "registry_version": ver,
            "file": os.path.basename(path),
            "sha256": registry_file_checksum(ver),
            "state": "active",
            "created_at": created,
        })
    return {"releases": releases}


def check_registry_drift() -> List[str]:
    """Return drift problems (empty when manifest, files and descriptors agree)."""
    problems: List[str] = []
    try:
        with open(_RELEASE_MANIFEST_PATH) as f:
            manifest = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        return [f"release manifest unreadable: {exc}"]
    if manifest != build_release_manifest():
        problems.append("widget_registry.release.json differs from regenerated manifest (checksum drift)")
    v1, _ = load_registry("widget_registry.v1")
    prev: Dict[str, Any] = v1
    for ver, schema_key in REGISTRY_SCHEMA_KEY_BY_VERSION.items():
        cur, _ = load_registry(ver)
        with open(REGISTRY_RELEASE_FILES[ver]) as f:
            raw = json.load(f)
        for wt in prev:
            if wt not in cur:
                problems.append(f"{ver} drops predecessor widget_type '{wt}'")
        if len(cur) != len(raw["entries"]):
            problems.append(f"duplicate widget_type in {ver}")
        for wt, e in cur.items():
            if e.get("status") != (e.get("release") or {}).get("state"):
                problems.append(f"{ver} {wt}: status != release.state")
        for e in raw["entries"]:
            wt = e.get("widget_type")
            has_plugin = "plugin" in e
            if (e.get("renderer") == "plugin") != has_plugin:
                problems.append(f"{ver} {wt}: plugin descriptor required iff renderer == 'plugin'")
            if has_plugin and e["plugin"].get("accepts_chart_spec") is False and e.get("allowed_chart_kinds"):
                problems.append(f"{ver} {wt}: allowed_chart_kinds must be empty for plugin without accepts_chart_spec")
            if e.get("phase") not in _V1_PHASES:
                problems.append(f"{ver} {wt}: phase '{e.get('phase')}' not in v1 enum")
        errs = _schema_errors(schema_key, raw)
        problems.extend(f"{ver} registry schema: {e['path']}: {e['message']}" for e in errs)
        prev = cur
    return problems
