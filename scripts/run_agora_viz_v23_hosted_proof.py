#!/usr/bin/env python3
"""Executable hosted proof runner for Agora Visualization v2.3 (R2).

Task: AGORA-VIZ-R2-HOSTED-PROOF-RUNNER-20261209.

Runs live, non-production checks against the served FE/BFF pair and writes a redacted
``evidence.json`` in the ``pantheon.agora.viz-v22-hosted-evidence.v1`` schema that
``scripts/verify_agora_viz_v22_hosted_acceptance.py`` validates (imported, never modified).

Fail-closed contract
--------------------
* A boolean is ``true`` in the evidence only when a probe observed it on the live system.
* A probe that raised, returned the wrong status/shape, or could not run is a failure.
* A key with no probe bound to it is *unproven* and is written as ``false``.
* An area is ``passed`` only if every required key is proven; otherwise ``failed``.
* Exit code is 0 only when the verifier accepts the generated evidence; otherwise 1.
* Static, human-reviewed inputs (merged PRs, retirement ledger) come only from
  ``--static-evidence``; when absent they are omitted and the verifier fails them.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_agora_viz_v22_hosted_acceptance as verifier  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
TASK_ID = "AGORA-VIZ-R2-HOSTED-PROOF-RUNNER-20261209"
DEFAULT_OUTPUT = REPO_ROOT / "docs" / "deployment" / "evidence" / TASK_ID / "evidence.json"
LIB = "/bff/agora/library"
PROOF_PREFIX = "v23-proof"
# createdAt of a desk workspace the BFF synthesized on read but never persisted (DESK_WORKSPACE_DEFAULT_CREATED_AT).
DEFAULT_DESK_CREATED_AT = "2026-01-01T00:00:00Z"
SHA40 = verifier.SHA40
SECRET_KEYS = re.compile(r"(secret|token|authorization|password|cookie|private_key)", re.I)
SSH_SCRIPT = REPO_ROOT / "scripts" / "dev_vm_ssh.sh"

# (status, headers, parsed-json-or-None)
Reply = "tuple[int, Mapping[str, str], Any]"
Transport = Callable[[str, str, Mapping[str, str], "Any | None"], "tuple[int, Mapping[str, str], Any]"]
ShellRunner = Callable[[str], "tuple[int, str]"]
BrowserCheck = Callable[[str], "list[str]"]


class ProofError(Exception):
    """A probe observed a contradiction (or could not observe at all): always a failure."""


# --------------------------------------------------------------------------- required evidence shape

def _journeys(*numbers: int) -> tuple[str, ...]:
    return tuple(f"journey_{n}" for n in numbers)


# area -> ((field, keys), ...) — mirrors verifier.check_areas exactly.
REQUIRED: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    area: (("checks", ("complete",)),) for area in verifier.AREAS
}
REQUIRED.update({
    "plugin_runtime": (("d1_trace", verifier.PLUGIN_TRACE),
                       ("cases", ("lifecycle", "data", "cleanup", "private_access", "pinned_artifacts"))),
    "library_experience": (("assets", verifier.LIBRARY_ASSET_KINDS), ("journeys", _journeys(1, 2, 3, 4, 5)),
                           ("flows", ("personal_collection", "search", "save_reuse", "share_publish", "install",
                                      "export_import", "recipient_binding"))),
    "version_lifecycle": (("journeys", _journeys(6, 7)),
                          ("flows", ("immutable_pins", "no_silent_upgrade", "upgrade_preview_apply", "rollback",
                                     "deprecation", "access_withdrawal", "revocation"))),
    "workspace_lifecycle": (("flows", ("library_template_same_path", "no_unsolicited_mutation")),),
    "product_boundaries": (("negative_controls", (
        "no_refresh_via_openclaw_mcp", "no_source_access_escalation", "no_internal_identity_leak_ui",
        "no_internal_identity_leak_errors", "no_internal_identity_leak_plugins",
        "no_internal_identity_leak_shared_recipes")), ("journeys", _journeys(2, 3, 8))),
    "canonical_contracts": (("checks", ("checksum_agreement_fe_bff_openclaw", "old_recipe_compat",
                                        "unsupported_version_explicit")),),
    "data_and_calculation": (("checks", ("source_query_identity_fe_be_cache", "per_bar_pit", "null_vs_zero",
                                         "factor_parity_versioned", "cold_request_bounds")),),
    "vega_lite": (("checks", ("adapter", "composition_selection_widgets", "csp_allowlist", "resize_cleanup",
                              "measured_budget")),),
    "resource_operation": (("checks", ("normalized_sql_index_counts", "indexed_plans", "concurrent_tenants",
                                       "migration_backfill", "cleanup_quota", "factor_cpu_queue_bounds",
                                       "per_route_renderer_build_costs")), ("journeys", _journeys(9, 10))),
})


def all_keys() -> list[str]:
    return [f"{area}.{fld}.{key}" for area, blocks in REQUIRED.items() for fld, keys in blocks for key in keys]


@dataclass
class Outcome:
    passed: bool
    detail: str


@dataclass
class Ledger:
    """key -> list of outcomes.  A key is proven only if it has >=1 outcome and all passed."""

    outcomes: dict[str, list[Outcome]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def record(self, keys: Sequence[str], passed: bool, detail: str) -> None:
        for key in keys:
            self.outcomes.setdefault(key, []).append(Outcome(bool(passed), detail))

    def proven(self, key: str) -> bool:
        items = self.outcomes.get(key, [])
        return bool(items) and all(o.passed for o in items)

    def refs(self, key: str) -> list[str]:
        return [o.detail for o in self.outcomes.get(key, [])]


# --------------------------------------------------------------------------- redaction

def redact(value: Any, secrets: Sequence[str] = ()) -> Any:
    if isinstance(value, Mapping):
        return {k: ("[REDACTED]" if SECRET_KEYS.search(str(k)) else redact(v, secrets)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, secrets) for v in value]
    if isinstance(value, str):
        out = value
        for secret in secrets:
            if secret and len(secret) >= 6:
                out = out.replace(secret, "[REDACTED]")
        return re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}", "Bearer [REDACTED]", out)
    return value


# --------------------------------------------------------------------------- transport

def default_transport(method: str, url: str, headers: Mapping[str, str], body: Any | None,
                      timeout: float = 30.0) -> "tuple[int, Mapping[str, str], Any]":
    if not url.startswith("https://"):
        raise ProofError(f"refusing non-https URL {url.split('?')[0]}")
    data = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
    hdrs = {"Accept": "application/json", "Cache-Control": "no-store", **headers}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - https enforced above
            status, raw, rh = int(response.status), response.read(4 * 1024 * 1024), dict(response.headers.items())
    except urllib.error.HTTPError as exc:
        status, raw, rh = int(exc.code), exc.read(256 * 1024), dict(exc.headers.items()) if exc.headers else {}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProofError(f"{method} {url.split('?')[0]} failed: {exc}") from exc
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        parsed = None
    return status, {k.lower(): v for k, v in rh.items()}, parsed


def find(obj: Any, key: str) -> Any:
    """First value for ``key`` anywhere in a nested JSON value (response envelopes vary by route)."""
    if isinstance(obj, Mapping):
        if key in obj and obj[key] not in (None, ""):
            return obj[key]
        for value in obj.values():
            hit = find(value, key)
            if hit is not None:
                return hit
    elif isinstance(obj, list):
        for value in obj:
            hit = find(value, key)
            if hit is not None:
                return hit
    return None


def dig(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if isinstance(cur, list) and part.isdigit():
            cur = cur[int(part)] if int(part) < len(cur) else None
        elif isinstance(cur, Mapping):
            cur = cur.get(part)
        else:
            return None
    return cur


@dataclass
class Actor:
    name: str
    token: str
    tenant: str


class Client:
    def __init__(self, bff: str, transport: Transport, requests_log: list[str] | None = None):
        self.bff = bff.rstrip("/")
        self.transport = transport
        self.log = requests_log if requests_log is not None else []

    def call(self, actor: Actor | None, method: str, path: str, body: Any | None = None, *,
             headers: Mapping[str, str] | None = None, tenant: str | None = None) -> "tuple[int, Mapping[str, str], Any]":
        hdrs: dict[str, str] = {}
        if actor is not None:
            hdrs["Authorization"] = f"Bearer {actor.token}"
            hdrs["X-Tenant-Id"] = tenant or actor.tenant
        hdrs.update(headers or {})
        reply = self.transport(method, f"{self.bff}{path}", hdrs, body)
        self.log.append(f"{method} {path.split('?')[0]} -> {reply[0]}")
        return reply

    def write(self, actor: Actor, method: str, path: str, body: Any | None = None, *, etag: str | None = None,
              key: str | None = None, tenant: str | None = None) -> "tuple[int, Mapping[str, str], Any]":
        hdrs = {"Idempotency-Key": key or f"{PROOF_PREFIX}-{uuid.uuid4().hex}"}
        if etag:
            hdrs["If-Match"] = etag
        return self.call(actor, method, path, body, headers=hdrs, tenant=tenant)


def expect(reply: "tuple[int, Mapping[str, str], Any]", allowed: Sequence[int], label: str) -> Any:
    if reply[0] not in allowed:
        err = json.dumps(redact(reply[2]), sort_keys=True)[:240] if reply[2] is not None else ""
        raise ProofError(f"{label}: HTTP {reply[0]} (expected {list(allowed)}) {err}".strip())
    return reply[2]


def denied(reply: "tuple[int, Mapping[str, str], Any]") -> bool:
    return reply[0] in (403, 404)


# --------------------------------------------------------------------------- run context

@dataclass
class Context:
    bff: str
    fe: str
    expected_bff_sha: str
    expected_fe_sha: str
    tenant_id: str
    foreign_tenant_id: str
    client: Client
    operator: Actor | None = None
    peer: Actor | None = None
    viewer: Actor | None = None
    admin: Actor | None = None  # security/admin role; only role permitted to POST /revoke
    fixtures: Mapping[str, Any] = field(default_factory=dict)
    created_assets: list[str] = field(default_factory=list)
    created_releases: list[tuple[str, str]] = field(default_factory=list)  # (owner key, release id)
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    shell: ShellRunner | None = None
    browser: BrowserCheck | None = None
    discovery_errors: list[str] = field(default_factory=list)
    be_repo: Path = REPO_ROOT
    static: Mapping[str, Any] = field(default_factory=dict)
    fe_repo: Path | None = None


def login(ctx: Context, name: str, client_id: str, secret: str) -> Actor:
    reply = ctx.client.call(None, "POST", "/bff/auth/dev-login", {
        "grant_type": "client_credentials", "client_id": client_id, "client_secret": secret})
    token = str(dig(expect(reply, (200,), f"{name} dev-login") or {}, "access_token") or "")
    if not token:
        raise ProofError(f"{name} dev-login returned no access_token")
    actor = Actor(name, token, ctx.tenant_id)
    me = expect(ctx.client.call(actor, "GET", "/bff/agora/me"), (200,), f"{name} /me")
    data = dig(me, "data") or {}
    subject = str(data.get("user_id") or data.get("operator_id") or "")
    if not subject or data.get("tenant_id") != ctx.tenant_id:
        raise ProofError(f"{name} identity did not resolve tenant {ctx.tenant_id}")
    actor.subject = subject  # type: ignore[attr-defined]
    return actor


# --------------------------------------------------------------------------- live checks

PLUGIN_MANIFEST_VERSION = verifier.PLUGIN_MANIFEST_VERSION
parse_plugin_manifest = verifier.parse_plugin_manifest


def expected_identity(ctx: Context) -> dict[str, Any]:
    declared = (ctx.static or {}).get("expected_identity") if isinstance(ctx.static, Mapping) else None
    declared = declared if isinstance(declared, Mapping) else {}
    return {"registry_release": declared.get("registry_release"),
            "plugin_artifacts": declared.get("plugin_artifacts") or []}


def expected_pair(ctx: Context) -> dict[str, Any]:
    return {"frontend_sha": ctx.expected_fe_sha, "backend_sha": ctx.expected_bff_sha, **expected_identity(ctx)}


def check_plugin_fixture(ctx: Context, observed: Mapping[str, Any], build: Mapping[str, Any]) -> None:
    """Check the Library sample against the reviewed inventory and its own Registry release.

    Inventory membership alone neither authorizes a plugin nor proves a D1 lifecycle step.
    """
    # Inline identity rows omit the ABI. Require the actual graph even on the inline path.
    rows = parse_plugin_manifest(build)
    problems = verifier.identity_problems(expected_pair(ctx), {**observed, "plugin_artifacts": rows}, lambda *_: None)
    if problems:
        raise ProofError("plugin-manifest.json: " + "; ".join(problems))

    widget = ctx.fixtures.get("plugin_widget_payload")
    plugin = dig(widget, "plugin")
    pins = dig(widget, "dependencyPins")
    if not isinstance(plugin, dict) or not isinstance(pins, dict):
        raise ProofError("plugin and dependencyPins are required")
    if pins.get("plugin") != {k: v for k, v in plugin.items() if k != "config"}:
        raise ProofError("dependencyPins.plugin must match plugin")
    version, checksum = widget.get("registryVersion"), widget.get("registryChecksum")
    for alias, value in (("registry_version", version), ("registry_checksum", checksum), ("render_mode", "plugin"),
                         ("dependency_pins", pins), ("runtimePins", pins), ("runtime_pins", pins)):
        if widget.get(alias, value) != value:
            raise ProofError(f"conflicting {alias} alias")
    if version != expected_identity(ctx)["registry_release"] or pins.get("registry") != {
            "version": version, "checksum": checksum}:
        raise ProofError("registryVersion / dependencyPins.registry disagree with the pinned Registry release")

    # parse_plugin_manifest imports the same BFF package for the canonical graph digest.
    from agora import widget_registry

    try:
        entries, actual = widget_registry.resolve_registry_pin(version, checksum)
    except widget_registry.RegistryPinError as exc:
        raise ProofError(f"{exc.code}: {exc}") from exc
    releases = json.loads(Path(widget_registry._RELEASE_MANIFEST_PATH).read_bytes())["releases"]
    matches = [r for r in releases if r["registry_version"] == version]
    if len(matches) != 1 or matches[0]["state"] != "active" or matches[0]["sha256"] != actual:
        raise ProofError(f"missing or inconsistent active Registry release {version} {actual}")
    if str(observed.get("registry_release_sha256")).removeprefix("sha256:") != actual.removeprefix("sha256:"):
        raise ProofError(f"/bff/version registry_release_sha256 differs from {version} {actual}")
    entry = entries.get(widget.get("widgetType"), {})
    if entry.get("status") != "active" or entry.get("renderer") != "plugin" or widget.get("renderMode") != "plugin":
        raise ProofError(f"expected active plugin widget in {version}")
    errors = widget_registry.plugin_pin_errors(plugin, entry.get("plugin"))
    if errors:
        raise ProofError(f"{version}: " + "; ".join(f"{e['code']} {e['path']}" for e in errors))

    key = (plugin["plugin_id"], plugin["plugin_version"])
    selected = [(row, artifact) for row, artifact in zip(rows, build["artifacts"])
                if (row["plugin_id"], row["plugin_version"]) == key]
    label = f"{version} {key[0]}@{key[1]}"
    if len(selected) != 1:
        raise ProofError(f"{label} expected one build artifact, found {len(selected)}")
    row, artifact = selected[0]
    abi = plugin["host_api_version"]
    if abi != artifact["host_api_version"] or abi != build.get("host_api_version"):
        raise ProofError(f"{label} host_api_version {abi} differs from build ABI")
    digest = plugin["artifact_digest"]
    if digest != row["artifact_digest"]:
        kind = "source_digest" if digest == artifact["source_digest"] else "artifact_digest"
        raise ProofError(f"{label} fixture and Registry pin {kind} {digest}, "
                         f"expected whole-graph artifact_digest {row['artifact_digest']}")


def check_identity(ctx: Context, fetch: Callable[[str], Mapping[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    problems: list[str] = []
    manifest = fetch(f"{ctx.fe}/deployment.json")
    version = fetch(f"{ctx.bff}/bff/version")
    observed = verifier.observe_deployment(ctx.fe, ctx.bff, fetch, manifest=manifest, version=version)
    for label, got, want in (("FE", observed["frontend_sha"], ctx.expected_fe_sha),
                             ("BFF /deployment.json", observed["backend_sha"], ctx.expected_bff_sha),
                             ("BFF /bff/version", observed["bff_version_sha"], ctx.expected_bff_sha)):
        if got != want:
            problems.append(f"{label} SHA {got!r} != expected {want!r}")
    if not str(observed.get("registry_release") or "").strip():
        problems.append("no registry release published by FE manifest or /bff/version")
    problems.extend(observed.get("identity_conflicts") or [])
    # Expected Registry release / plugin identities come from the reviewed static evidence, never from the
    # served documents; the verifier compares the two and an undeclared expectation cannot be accepted.
    expected = expected_identity(ctx)
    if problems:
        pass  # observation already failed; comparing an incomplete observation would only repeat the cause
    elif not expected["registry_release"] or not expected["plugin_artifacts"]:
        problems.append("static evidence expected_identity {registry_release, plugin_artifacts} not declared")
    else:
        problems.extend(verifier.identity_problems(expected_pair(ctx), observed, lambda *_: None))
    return observed, problems


def lookup_desk_workspace(ctx: Context, actor: Actor) -> tuple[str, str]:
    """(workspace_id, etag) of ``actor``'s own desk workspace via the real read route.

    The BFF exposes no workspace list/create route; ``GET /trading-room/workspaces/lookup`` without a
    strategy returns the caller's desk workspace (built on first read, scoped to that caller), which is
    exactly the recipient-owned workspace an install binds to.  Nothing is fabricated: no id => ProofError.

    A never-saved default desk workspace has no stored record, so install apply and widget-runtime status
    would 404 on it.  It is persisted first through the user layout route with a move to the widget's
    current position, and the post-write ETag is returned.  An already persisted workspace is not written.
    """
    reply = ctx.client.call(actor, "GET", "/bff/agora/trading-room/workspaces/lookup")
    body = expect(reply, (200,), f"{actor.name} workspace lookup")
    workspace_id = str(dig(body, "data.id") or "")
    etag = str(reply[1].get("etag") or "")
    if not workspace_id or not etag:
        raise ProofError(f"{actor.name} workspace lookup returned no id/etag")
    ws = dig(body, "data") or {}
    if ws.get("createdAt") != DEFAULT_DESK_CREATED_AT:
        return workspace_id, etag
    widget = next((w for view in ws.get("views") or [] if isinstance(view, Mapping)
                   for w in view.get("widgets") or [] if isinstance(w, Mapping)), None)
    if widget is None or not widget.get("id"):
        raise ProofError(f"{actor.name} default desk workspace has no widget to persist it with")
    placement = widget.get("placement") or {}
    patched = ctx.client.write(actor, "PATCH", f"/bff/agora/trading-room/workspaces/{workspace_id}/layout", {
        "operations": [{"kind": "move_widget", "widgetId": widget["id"],
                        "payload": {"x": placement.get("x", 0), "y": placement.get("y", 0)}}]}, etag=etag)
    expect(patched, (200,), f"{actor.name} workspace persist")
    etag = str(patched[1].get("etag") or "")
    if not etag:
        raise ProofError(f"{actor.name} workspace persist returned no etag")
    return workspace_id, etag


def resolve_auto_fixtures(ctx: Context) -> None:
    """Resolve ``workspace_ids.peer`` and ``plugin_status_context`` when absent or ``"auto"``.

    Failures are recorded in ``ctx.discovery_errors`` (not raised) so only the keys that depend on the
    unresolved fixture fail closed; an explicitly supplied value is never overwritten.
    """
    fx = dict(ctx.fixtures)
    ids = dict(fx.get("workspace_ids") or {})
    if ids.get("peer") in (None, "", "auto") and ctx.peer is not None:
        try:
            ids["peer"], _ = lookup_desk_workspace(ctx, ctx.peer)
        except ProofError as exc:
            ids.pop("peer", None)
            ctx.discovery_errors.append(f"peer workspace discovery FAILED: {exc}")
    fx["workspace_ids"] = ids
    pctx = fx.get("plugin_status_context")
    if pctx == "auto" and ctx.operator is not None:
        try:
            workspace_id, etag = lookup_desk_workspace(ctx, ctx.operator)
            fx["plugin_status_context"] = {"kind": "workspace", "id": workspace_id, "revision": etag}
        except ProofError as exc:
            fx.pop("plugin_status_context", None)
            ctx.discovery_errors.append(f"plugin_status_context discovery FAILED: {exc}")
    ctx.fixtures = fx


def check_library(ctx: Context, ledger: Ledger) -> None:
    """Library §11 journeys 1-10 against the live BFF.  Each step either observes or raises."""
    fx, op, peer, viewer, c = ctx.fixtures, ctx.operator, ctx.peer, ctx.viewer, ctx.client
    if not (op and peer and viewer):
        raise ProofError("operator/peer/viewer sessions not established")
    title = f"{PROOF_PREFIX}-{ctx.run_id}"

    def create(kind: str, payload: Mapping[str, Any], name: str) -> tuple[str, str]:
        reply = c.write(op, "POST", f"{LIB}/assets", {"assetKind": kind, "title": f"{title}-{name}", "payload": payload,
                                                  "canExport": True})
        body = expect(reply, (201,), f"create {kind}")
        asset_id = str(find(body, "assetId") or "")
        if not asset_id:
            raise ProofError(f"create {kind}: no assetId in response")
        ctx.created_assets.append(asset_id)
        return asset_id, str(reply[1].get("etag") or "")

    def publish(asset_id: str, etag: str, visibility: str = "tenant_published", **extra: Any) -> str:
        pre = expect(c.call(op, "POST", f"{LIB}/assets/{asset_id}/publish-preview", {"targetVisibility": visibility}),
                     (200,), "publish-preview")
        data = pre.get("data", pre)
        body = {"targetVisibility": visibility, "confirmationToken": data.get("confirmationToken"),
                "previewDigest": data.get("previewDigest"), **extra}
        reply = c.write(op, "POST", f"{LIB}/assets/{asset_id}/releases", body, etag=etag)
        release_id = str(find(expect(reply, (201,), "publish release"), "releaseId") or "")
        if not release_id:
            raise ProofError("publish: no releaseId")
        ctx.created_releases.append(("operator", release_id))
        return release_id

    def current_etag(actor: Actor, asset_id: str) -> str:
        return str(c.call(actor, "GET", f"{LIB}/assets/{asset_id}")[1].get("etag") or "")

    def step(keys: Sequence[str], label: str, fn: Callable[[], str]) -> None:
        try:
            ledger.record(keys, True, f"{label}: {fn()}")
        except (ProofError, KeyError, TypeError, ValueError) as exc:
            ledger.record(keys, False, f"{label} FAILED: {exc}")

    widget, template = fx.get("widget_payload"), fx.get("template_payload")
    wsid = fx.get("workspace_ids") or {}
    state: dict[str, Any] = {}

    # ---- journey 1: save widget + template, collect, search, reuse
    def j1() -> str:
        if not isinstance(widget, Mapping) or not isinstance(template, Mapping):
            raise ProofError("fixtures.widget_payload / template_payload missing (cannot author proof assets)")
        state["w"], state["w_etag"] = create("widget", widget, "widget")
        state["t"], state["t_etag"] = create("workspace_template", template, "template")
        expect(c.write(op, "POST", f"{LIB}/collections", {"assetId": state["w"]}), (201,), "collect")
        hits = json.dumps(expect(c.call(op, "GET", f"{LIB}/search?q={title}&scope=mine"), (200,), "search"))
        if state["w"] not in hits or state["t"] not in hits:
            raise ProofError("search did not return both saved assets")
        expect(c.call(op, "GET", f"{LIB}/assets/{state['w']}"), (200,), "reuse read")
        return "widget+template saved, collected, searchable"
    step(("library_experience.journeys.journey_1", "library_experience.assets.widget",
          "library_experience.assets.workspace_template", "library_experience.flows.personal_collection",
          "library_experience.flows.search", "library_experience.flows.save_reuse"), "journey_1", j1)

    # ---- journey 2: private names/counts/payloads are not discoverable
    def j2() -> str:
        w = state.get("w")
        if not w:
            raise ProofError("journey_1 produced no asset to attack")
        for actor in (peer, viewer):
            if not denied(c.call(actor, "GET", f"{LIB}/assets/{w}")):
                raise ProofError(f"{actor.name} could read a private asset by id")
            if title in json.dumps(expect(c.call(actor, "GET", f"{LIB}/search?q={title}&scope=all"), (200,), "peer search")):
                raise ProofError(f"{actor.name} search leaked a private title")
        # routes/library.py does not inspect X-Tenant-Id, so the foreign-tenant negative control uses a route
        # that enforces it (/bff/agora/me, as probe_agora_hosted_service_journey does): exactly 403.
        cross = c.call(op, "GET", "/bff/agora/me", tenant=ctx.foreign_tenant_id)
        if cross[0] != 403:
            raise ProofError(f"foreign-tenant /bff/agora/me returned HTTP {cross[0]}, expected 403")
        return "peer/viewer denied by id and search; foreign-tenant identity scope refused (403)"
    step(("library_experience.journeys.journey_2", "product_boundaries.journeys.journey_2"), "journey_2", j2)

    # ---- journey 3 + 6 + 7: publish, install as peer, pins, upgrade, rollback, unlist, deprecate, revoke
    def install_preview(release_id: str) -> tuple[str, str, str]:
        reply = c.write(peer, "POST", f"{LIB}/installations/preview",
                        {"releaseId": release_id, "workspaceId": str(wsid.get("peer") or "")})
        body = expect(reply, (201,), "install preview")
        preview_id, inst = str(find(body, "previewId") or ""), str(find(body, "installationId") or "")
        if not preview_id:
            raise ProofError("install preview: no previewId")
        return preview_id, inst, str(reply[1].get("etag") or "")

    def j3() -> str:
        if not wsid.get("peer") or not state.get("t"):
            raise ProofError("fixtures.workspace_ids.peer or journey_1 template missing")
        state["rel1"] = publish(state["t"], state["t_etag"])
        preview_id, _inst, etag = install_preview(state["rel1"])
        body = expect(c.write(peer, "POST", f"{LIB}/installations/apply", {"previewId": preview_id}, etag=etag or None),
                      (200, 201), "install apply")
        state["inst"] = str(find(body, "installationId") or "")
        if not state["inst"]:
            raise ProofError("install apply: no installationId")
        blob = json.dumps(body)
        if getattr(op, "subject", "\0") in blob:
            raise ProofError("author identity present in recipient install result")
        return "tenant-published release installed by peer with peer binding"
    step(("library_experience.journeys.journey_3", "product_boundaries.journeys.journey_3",
          "library_experience.flows.share_publish", "library_experience.flows.install",
          "library_experience.flows.recipient_binding"), "journey_3", j3)

    def j4() -> str:
        w = state.get("w")
        if not w:
            raise ProofError("no asset to export")
        pkg = find(expect(c.write(op, "POST", f"{LIB}/assets/{w}/export"), (200, 201), "export"), "package")
        if not isinstance(pkg, Mapping):
            raise ProofError("export returned no package")
        imp = expect(c.write(op, "POST", f"{LIB}/import", {"package": pkg}), (201,), "import")
        imported = str(find(imp, "assetId") or "")
        if imported:
            ctx.created_assets.append(imported)
        forged = dict(pkg, title=f"{title}-forged", payload_digest="0" * 64, dependency_lock={"forged": True})
        if c.write(op, "POST", f"{LIB}/import", {"package": forged})[0] < 400:
            raise ProofError("import accepted a forged/mismatched package")
        evil = dict(pkg, title=f"{title}-evil", script="alert(1)")
        if c.write(op, "POST", f"{LIB}/import", {"package": evil})[0] < 400:
            raise ProofError("import accepted unsupported executable content")
        return "export->private import ok; forged/executable packages rejected"
    step(("library_experience.journeys.journey_4", "library_experience.flows.export_import"), "journey_4", j4)

    def j5() -> str:
        vega, plugin = fx.get("vega_widget_payload"), fx.get("plugin_widget_payload")
        if not isinstance(vega, Mapping) or not isinstance(plugin, Mapping):
            raise ProofError("fixtures.vega_widget_payload / plugin_widget_payload missing")
        for name, payload in (("vega", vega), ("plugin", plugin)):
            aid, etag = create("widget", payload, name)
            rel = publish(aid, etag)
            expect(c.call(op, "GET", f"{LIB}/releases/{rel}"), (200,), f"{name} release readback")
        return "vega and plugin definitions saved and published through the Library authority"
    step(("library_experience.journeys.journey_5",), "journey_5", j5)

    def j6() -> str:
        inst, w_t = state.get("inst"), state.get("t")
        if not inst or not w_t:
            raise ProofError("journey_3 installation missing")
        pinned = find(expect(c.call(peer, "GET", f"{LIB}/installations/{inst}"), (200,), "pin"), "releaseId")
        updated = expect(c.write(op, "PATCH", f"{LIB}/assets/{w_t}", {"description": f"v2 {ctx.run_id}"},
                                 etag=current_etag(op, w_t)), (200,), "edit draft")
        del updated
        state["rel2"] = publish(w_t, current_etag(op, w_t))
        after = find(expect(c.call(peer, "GET", f"{LIB}/installations/{inst}"), (200,), "pin after"), "releaseId")
        if pinned != after or after != state["rel1"]:
            raise ProofError("publishing v2 changed an existing installation pin")
        prev = c.write(peer, "POST", f"{LIB}/installations/{inst}/upgrade-preview", {"targetReleaseId": state["rel2"]})
        pid = str(find(expect(prev, (200, 201), "upgrade preview"), "previewId") or "")
        applied = expect(c.write(peer, "POST", f"{LIB}/installations/{inst}/upgrade-apply", {"previewId": pid},
                                 etag=str(prev[1].get("etag") or "") or None), (200, 201), "upgrade apply")
        # upgrade supersedes the old installation; rollback must target the NEW (active) one.
        new_inst = str(dig(applied, "data.installationId") or find(applied, "installationId") or "")
        if not new_inst or new_inst == inst:
            raise ProofError("upgrade apply returned no new installationId")
        state["inst_upgraded"] = new_inst
        rprev = c.write(peer, "POST", f"{LIB}/installations/{new_inst}/rollback-preview", {})
        rid = str(find(expect(rprev, (200, 201), "rollback preview"), "previewId") or "")
        expect(c.write(peer, "POST", f"{LIB}/installations/{new_inst}/rollback-apply", {"previewId": rid},
                       etag=str(rprev[1].get("etag") or "") or None), (200, 201), "rollback apply")
        return "pin stable across publish; explicit upgrade and rollback applied"
    step(("version_lifecycle.journeys.journey_6", "version_lifecycle.flows.immutable_pins",
          "version_lifecycle.flows.no_silent_upgrade", "version_lifecycle.flows.upgrade_preview_apply",
          "version_lifecycle.flows.rollback"), "journey_6", j6)

    def j7() -> str:
        rel, inst = state.get("rel2") or state.get("rel1"), state.get("inst")
        if not rel or not inst or not wsid.get("peer"):
            raise ProofError("prerequisite release/installation missing")
        pending, _i, etag = install_preview(rel)
        expect(c.write(op, "POST", f"{LIB}/releases/{rel}/unlist"), (200, 201), "unlist")
        if c.write(peer, "POST", f"{LIB}/installations/apply", {"previewId": pending}, etag=etag or None)[0] < 400:
            raise ProofError("apply succeeded after unlist between preview and apply")
        if c.write(peer, "POST", f"{LIB}/installations/preview",
                   {"releaseId": rel, "workspaceId": str(wsid["peer"])})[0] < 400:
            raise ProofError("preview succeeded for an unlisted release by direct id")
        expect(c.call(peer, "GET", f"{LIB}/installations/{inst}"), (200,), "existing installation survives unlist")
        expect(c.write(op, "POST", f"{LIB}/releases/{state['rel1']}/deprecate", {"reason": "v23 proof"}),
               (200, 201), "deprecate")
        admin = ctx.admin
        if admin is None:
            raise ProofError("revoke requires the admin dev-login session (agora:security:revoke); not configured")
        if c.write(op, "POST", f"{LIB}/releases/{state['rel1']}/revoke", {"reason": "v23 proof"})[0] != 403:
            raise ProofError("operator role was not refused (403) on /revoke")
        expect(c.write(admin, "POST", f"{LIB}/releases/{state['rel1']}/revoke", {"reason": "v23 proof"}),
               (200, 201), "revoke")
        return "unlist/deprecate/revoke enforced; existing installation preserved"
    step(("version_lifecycle.journeys.journey_7", "version_lifecycle.flows.deprecation",
          "version_lifecycle.flows.access_withdrawal", "version_lifecycle.flows.revocation"), "journey_7", j7)

    def j8() -> str:
        w = state.get("w")
        if not w:
            raise ProofError("no asset")
        if c.write(viewer, "POST", f"{LIB}/assets", {"assetKind": "widget", "title": f"{title}-viewer",
                                                       "payload": widget or {}})[0] not in (401, 403):
            raise ProofError("viewer role could create a Library asset")
        if c.write(peer, "PATCH", f"{LIB}/assets/{w}", {"description": "x"}, etag=state.get("w_etag"))[0] < 400:
            raise ProofError("peer could mutate another user's private asset")
        return "viewer write and peer cross-user mutation refused"
    step(("product_boundaries.journeys.journey_8", "product_boundaries.negative_controls.no_source_access_escalation"),
         "journey_8", j8)

    def j9() -> str:
        key = f"{PROOF_PREFIX}-{ctx.run_id}-replay"
        body = {"assetKind": "widget", "title": f"{title}-replay", "payload": widget or {}}
        first = c.write(op, "POST", f"{LIB}/assets", body, key=key)
        second = c.write(op, "POST", f"{LIB}/assets", body, key=key)
        a, b = find(expect(first, (201,), "first"), "assetId"), find(expect(second, (200, 201), "replay"), "assetId")
        if a:
            ctx.created_assets.append(str(a))
        if a != b or str(second[1].get("idempotency-replayed", "")).lower() != "true":
            raise ProofError("idempotent replay did not return the original result with Idempotency-Replayed")

        if not state.get("w"):
            raise ProofError("journey_1 produced no asset to race on")
        race_etag = current_etag(op, state["w"])
        if not race_etag:
            raise ProofError("no ETag readable for the CAS race target")

        def racer(i: int) -> int:
            return c.write(op, "PATCH", f"{LIB}/assets/{state['w']}", {"description": f"race {i}"},
                           etag=race_etag)[0]
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            codes = list(pool.map(racer, range(4)))
        if sorted(codes) != [200, 412, 412, 412]:
            raise ProofError(f"concurrent same-If-Match writes must yield exactly one 200 and three 412, got {codes}")
        return f"replay deduplicated; concurrent same-etag writes {codes}"
    step(("resource_operation.journeys.journey_9",), "journey_9", j9)


def cleanup(ctx: Context, ledger: Ledger) -> None:
    """Delete only proof-created data; revoke proof releases.  Failure here fails cleanup keys."""
    c, op = ctx.client, ctx.operator
    # Library delete/revoke proves Library cleanup only; plugin host teardown is NOT exercised here, so
    # plugin_runtime.cases.cleanup stays unproven unless a declared fixture probe observes it.
    keys = ("resource_operation.checks.cleanup_quota",)
    if op is None:
        ledger.record(keys, False, "cleanup could not run: no operator session")
        return
    failures: list[str] = []
    for _, rel in ctx.created_releases:
        if ctx.admin is not None:
            reply = c.write(ctx.admin, "POST", f"{LIB}/releases/{rel}/revoke", {"reason": "v23 proof cleanup"})
        else:  # publisher-permitted withdrawal; operator cannot /revoke
            reply = c.write(op, "POST", f"{LIB}/releases/{rel}/unlist")
        if reply[0] >= 400 and reply[0] != 409:
            failures.append(f"revoke {rel}: HTTP {reply[0]}")
    for asset in ctx.created_assets:
        etag = str(c.call(op, "GET", f"{LIB}/assets/{asset}")[1].get("etag") or "")
        reply = c.write(op, "DELETE", f"{LIB}/assets/{asset}", etag=etag or None)
        if reply[0] >= 400 and reply[0] != 404:
            failures.append(f"delete {asset}: HTTP {reply[0]}")
    if not ctx.created_assets and not ctx.created_releases:
        ledger.record(keys, False, "cleanup: nothing proof-owned was created, so removal is unobserved")
    elif failures:
        ledger.record(keys, False, "cleanup FAILED: " + "; ".join(failures))
    else:
        ledger.record(keys, True, f"cleanup removed {len(ctx.created_assets)} assets, revoked {len(ctx.created_releases)} releases")


def check_concurrent_tenants(ctx: Context, ledger: Ledger) -> None:
    keys = ("resource_operation.checks.concurrent_tenants",)
    c, op = ctx.client, ctx.operator
    try:
        if op is None:
            raise ProofError("no operator session")

        def read(tenant: str) -> int:
            # /bff/agora/me enforces X-Tenant-Id; /bff/agora/library/* does not inspect it.
            return c.call(op, "GET", "/bff/agora/me", tenant=tenant)[0]
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            own = list(pool.map(read, [ctx.tenant_id] * 3))
            foreign = list(pool.map(read, [ctx.foreign_tenant_id] * 3))
        if any(code != 200 for code in own) or any(code != 403 for code in foreign):
            raise ProofError(f"own tenant {own}, foreign tenant {foreign}")
        ledger.record(keys, True, f"concurrent own={own} foreign-denied={foreign}")
    except (ProofError, OSError) as exc:
        ledger.record(keys, False, f"concurrent_tenants FAILED: {exc}")


def check_plugin_status_lease(ctx: Context, ledger: Ledger) -> None:
    keys = ("plugin_runtime.cases.lifecycle",)
    ids = ctx.fixtures.get("plugin_widget_ids")
    try:
        pctx = ctx.fixtures.get("plugin_status_context")
        if not ids or ctx.operator is None:
            raise ProofError("fixtures.plugin_widget_ids missing")
        if not (isinstance(pctx, Mapping) and all(isinstance(pctx.get(k), str) and pctx.get(k)
                                                   for k in ("kind", "id", "revision"))):
            raise ProofError("fixtures.plugin_status_context {kind,id,revision} missing")
        request = {"request_version": "1.0",
                   "context": {"kind": pctx["kind"], "id": pctx["id"], "revision": pctx["revision"]},
                   "widget_ids": list(ids)}
        body = expect(ctx.client.call(ctx.operator, "POST", "/bff/agora/widget-runtime/status", request),
                      (200,), "widget-runtime status")
        data = body.get("data", body)
        checked, valid = verifier._ts(data.get("checked_at")), verifier._ts(data.get("valid_until"))
        if not checked or not valid or int((valid - checked).total_seconds()) != 120:
            raise ProofError(f"status lease is not 120s: {data.get('checked_at')}..{data.get('valid_until')}")
        ledger.record(keys, True, "plugin status lease is exactly 120s")
    except (ProofError, AttributeError) as exc:
        ledger.record(keys, False, f"plugin status lease FAILED: {exc}")


DEFAULT_PSQL = "docker compose -p pantheon -f docker-compose.yml exec -T postgres psql -U postgres -d pantheon -At"
SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def agora_schema(ctx: Context) -> str:
    schema = str(ctx.fixtures.get("agora_schema") or os.environ.get("AGORA_SCHEMA") or "agora")
    if not SCHEMA_RE.fullmatch(schema):
        raise ProofError(f"unsafe AGORA schema name {schema!r}")
    return schema


def remote_psql(ctx: Context, sql: str) -> str:
    """Run one SQL statement on the dev VM.  DEV_REMOTE_DIR is expanded LOCALLY and shell-quoted, because the
    remote shell never sees our environment; the SQL is quoted as a single argument."""
    if ctx.shell is None:
        raise ProofError("no SSH/compose transport configured")
    remote_dir = os.environ.get("DEV_REMOTE_DIR", "").strip()
    if not remote_dir:
        raise ProofError("DEV_REMOTE_DIR is not set")
    psql = str(ctx.fixtures.get("psql_command") or os.environ.get("AGORA_PSQL_COMMAND") or DEFAULT_PSQL)
    rc, out = ctx.shell(f"cd {shlex.quote(remote_dir)} && {psql} -c {shlex.quote(sql)}")
    if rc != 0:
        raise ProofError(f"psql exited {rc}")
    return out.strip()


def check_postgres(ctx: Context, ledger: Ledger) -> None:
    """SQL index counts, EXPLAIN plans and storage-budget readback via SSH/compose (no hosted mutation)."""
    idx_keys = ("resource_operation.checks.normalized_sql_index_counts",)
    plan_keys = ("resource_operation.checks.indexed_plans",)
    if ctx.shell is None:
        ledger.record(idx_keys + plan_keys, False, "no SSH/compose transport configured; Postgres unobserved")
        return
    schema = agora_schema(ctx)

    def run(sql: str) -> str:
        return remote_psql(ctx, sql)
    try:
        count = int(run(f"select count(*) from pg_indexes where schemaname = '{schema}' and tablename like 'library\\_%'").splitlines()[-1])
        if count < 1:
            raise ProofError("no library_* indexes found")
        ledger.record(idx_keys, True, f"{count} library_* indexes observed")
    except (ProofError, ValueError, IndexError) as exc:
        ledger.record(idx_keys, False, f"index count FAILED: {exc}")
    try:
        sql = str(ctx.fixtures.get("explain_sql") or
                  f"select search_row_id from {schema}.library_search_index where tenant_id = 'x' limit 1")
        plan = run(f"set enable_seqscan=off; explain (format json) {sql}")
        text = plan[plan.index("["):] if "[" in plan else plan
        node = json.dumps(json.loads(text))
        if "Index" not in node or "Seq Scan" in node:
            raise ProofError("plan is not index-driven")
        ledger.record(plan_keys, True, "EXPLAIN of search ACL query is index-driven")
    except (ProofError, ValueError) as exc:
        ledger.record(plan_keys, False, f"EXPLAIN FAILED: {exc}")


def run_fixture_probes(ctx: Context, ledger: Ledger) -> None:
    """Data-driven HTTP probes: each declares the evidence key it proves and the assertions to observe."""
    for probe in ctx.fixtures.get("probes") or []:
        keys = [k for k in probe.get("keys", []) if k in all_keys()]
        label = str(probe.get("id") or probe.get("path"))
        if not keys:
            ledger.notes.append(f"probe {label} declares no valid evidence keys; ignored")
            continue
        actor = {"operator": ctx.operator, "peer": ctx.peer, "viewer": ctx.viewer, "anonymous": None}.get(
            probe.get("actor", "operator"))
        try:
            if actor is None and probe.get("actor") != "anonymous":
                raise ProofError("actor session unavailable")
            reply = ctx.client.call(actor, probe.get("method", "GET"), str(probe["path"]), probe.get("body"))
            if reply[0] != int(probe.get("expect_status", 200)):
                raise ProofError(f"HTTP {reply[0]} != {probe.get('expect_status', 200)}")
            for assertion in probe.get("assert", []):
                got = dig(reply[2], assertion["path"])
                if "equals" in assertion and got != assertion["equals"]:
                    raise ProofError(f"{assertion['path']}={got!r} != {assertion['equals']!r}")
                if assertion.get("exists") and got in (None, "", [], {}):
                    raise ProofError(f"{assertion['path']} missing")
                if "lte" in assertion and not (isinstance(got, (int, float)) and got <= assertion["lte"]):
                    raise ProofError(f"{assertion['path']}={got!r} > {assertion['lte']}")
                if "gte" in assertion and not (isinstance(got, (int, float)) and got >= assertion["gte"]):
                    raise ProofError(f"{assertion['path']}={got!r} < {assertion['gte']}")
            ledger.record(keys, True, f"probe {label}")
        except (ProofError, KeyError, TypeError, ValueError) as exc:
            ledger.record(keys, False, f"probe {label} FAILED: {exc}")



# --------------------------------------------------------------------------- source / PG / browser verifiers
# Fixture-declared, fail-closed checks.  Source checks read the *checked-out* trees, and only after proving the
# tree's HEAD is exactly the expected deployed SHA of that repo (BFF = --be-repo, FE = --fe-repo); a missing or
# mismatched tree fails every check bound to it.  Nothing here reads area_attestations.

def _git(repo: Path, *argv: str) -> "tuple[int, str]":
    proc = subprocess.run(["git", "-C", str(repo), *argv], capture_output=True, text=True, timeout=60, check=False)
    return proc.returncode, proc.stdout


def _repo_for(ctx: Context, name: str) -> "tuple[Path, str]":
    if name == "be":
        repo, expected = ctx.be_repo, ctx.expected_bff_sha
    elif name == "fe":
        repo, expected = ctx.fe_repo, ctx.expected_fe_sha
    else:
        raise ProofError(f"unknown repo {name!r}")
    if repo is None or not Path(repo).is_dir():
        raise ProofError(f"{name} checkout unavailable (pass --fe-repo for execute-plans)")
    rc, head = _git(Path(repo), "rev-parse", "HEAD")
    if rc != 0 or head.strip() != expected:
        raise ProofError(f"{name} checkout HEAD {head.strip()[:12] or '?'} != expected {expected[:12]}")
    return Path(repo), expected


def _safe_rel(path: str) -> str:
    if not path or path.startswith("/") or ".." in Path(path).parts:
        raise ProofError(f"unsafe repo path {path!r}")
    return path


def _read_blob(repo: Path, sha: str, path: str) -> bytes:
    proc = subprocess.run(["git", "-C", str(repo), "show", f"{sha}:{_safe_rel(path)}"], capture_output=True,
                          timeout=60, check=False)
    if proc.returncode != 0:
        raise ProofError(f"{path} not present at {sha[:12]}")
    return proc.stdout


def _git_tree_exists(repo: Path, sha: str, rel: str) -> None:
    rc, _ = _git(repo, "cat-file", "-e", f"{sha}:{_safe_rel(rel)}")
    if rc != 0:
        raise ProofError(f"{rel} not present at {sha[:12]}; grep_absent fails closed")


def _canonical_json_sha(raw_bytes: bytes) -> str:
    return hashlib.sha256(json.dumps(json.loads(raw_bytes), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _pointer(doc: Any, pointer: str) -> Any:
    cur = doc
    for part in [p for p in pointer.split("/") if p]:
        cur = cur[int(part)] if isinstance(cur, list) else cur[part]
    return cur


_FE_BUILD_CACHE: dict[str, Path] = {}
_GZIP_RE = re.compile(r"^\|\s*(Initial management entry|Evidence route chunk)\s*\|\s*(\S+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(true|false)\s*\|", re.M)


def _fe_production_build(repo: Path, timeout: int) -> Path:
    """One real ``vite build`` of the pinned FE checkout (cached per run). Fails closed without the public build config."""
    key = str(repo)
    if key in _FE_BUILD_CACHE:
        return _FE_BUILD_CACHE[key]
    missing = [n for n in ("VITE_GCP_IDENTITY_API_KEY", "VITE_GCP_IDENTITY_PROJECT_ID", "VITE_GCP_IDENTITY_AUTH_DOMAIN")
               if not os.environ.get(n)]
    if missing:
        raise ProofError("public FE build config missing (" + ", ".join(missing) + "); cannot run the production build")
    out = Path(tempfile.mkdtemp(prefix="agora-viz-fe-dist-"))
    proc = subprocess.run(["npx", "--no-install", "vite", "build", "--outDir", str(out), "--emptyOutDir"], cwd=str(repo),
                          capture_output=True, text=True, timeout=timeout, check=False,
                          env={**os.environ, "CI": "1", "NO_COLOR": "1"})
    if proc.returncode != 0 or not (out / "assets").is_dir():
        raise ProofError(f"vite build rc={proc.returncode}: {(proc.stdout + proc.stderr).strip()[-200:]}")
    _FE_BUILD_CACHE[key] = out
    return out


def _fe_build_budget(repo: Path, check: Mapping[str, Any]) -> str:
    """SD_FREEZE_VEGA_LITE 2.3: production build + existing bundle-budget gate + measured lazy chunk costs."""
    dist = _fe_production_build(repo, int(check.get("timeout", 900)))
    gate = subprocess.run(["node", "scripts/bundle-budget-check.mjs"], cwd=str(repo), capture_output=True, text=True,
                          timeout=300, check=False,
                          env={**os.environ, "PANTHEON_BUNDLE_SKIP_BUILD": "1", "PANTHEON_BUNDLE_DIST_DIR": str(dist),
                               "PANTHEON_LOAD_BASELINE_OUT_DIR": str(dist / "audit")})
    rows = {m.group(1): m for m in _GZIP_RE.finditer(gate.stdout)}
    if gate.returncode != 0 or len(rows) != 2 or any(m.group(5) != "true" for m in rows.values()):
        raise ProofError(f"bundle-budget-check gate failed rc={gate.returncode}: {gate.stdout.strip()[-200:]}")
    parts = [f"{name}={m.group(3)}B gzip (budget {m.group(4)}B)" for name, m in rows.items()]
    assets = dist / "assets"
    entry_name = rows["Initial management entry"].group(2)
    entry_text = (assets / entry_name).read_text("utf-8", "replace")
    index_html = (dist / "index.html").read_text("utf-8", "replace")
    for label, pattern in (check.get("chunks") or {}).items():
        names = [p for p in assets.iterdir() if p.suffix == ".js" and re.search(pattern, p.name)]
        if not names:
            raise ProofError(f"lazy chunk {label} /{pattern}/ not emitted by the production build")
        chunk = max(names, key=lambda p: p.stat().st_size)
        if chunk.name == entry_name:
            raise ProofError(f"{label} is the entry chunk, not a lazy chunk")
        if re.search(r"(?:from|import)\s*[\"']\./" + re.escape(chunk.name) + r"[\"']", entry_text) or chunk.name in index_html:
            raise ProofError(f"{label} chunk {chunk.name} is eagerly loaded by the entry")
        parts.append(f"{label}={chunk.name} {len(zlib.compress(chunk.read_bytes(), 9))}B gzip (lazy)")
    return "; ".join(parts)


def run_source_check(ctx: Context, check: Mapping[str, Any]) -> str:
    """Return a human-readable observation, or raise ProofError."""
    kind = check.get("type")
    if kind == "files_sha_equal":
        digests = {}
        for ref in check["files"]:
            repo, sha = _repo_for(ctx, ref["repo"])
            data = _read_blob(repo, sha, ref["path"])
            digests[f"{ref['repo']}:{ref['path']}"] = _canonical_json_sha(data) if ref.get("json") else hashlib.sha256(data).hexdigest()
        if len(set(digests.values())) != 1:
            raise ProofError("digest disagreement: " + ", ".join(f"{k}={v[:12]}" for k, v in digests.items()))
        return f"{len(digests)} files share sha256 {next(iter(digests.values()))[:12]}"
    repo, sha = _repo_for(ctx, check.get("repo", "be"))
    if kind == "grep_present":
        text = _read_blob(repo, sha, check["path"]).decode("utf-8", "replace")
        for pattern in check["patterns"]:
            if not re.search(pattern, text, re.M):
                raise ProofError(f"{check['path']} lacks /{pattern}/")
        return f"{check['path']} contains {len(check['patterns'])} required pattern(s)"
    if kind == "grep_absent":
        for rel in check["paths"]:
            _git_tree_exists(repo, sha, rel)
        rc, out = _git(repo, "grep", "-I", "-l", "-E", check["pattern"], sha, "--", *[_safe_rel(p) for p in check["paths"]])
        if rc == 0:
            raise ProofError(f"/{check['pattern']}/ still present in {out.strip().splitlines()[:3]}")
        if rc != 1:
            raise ProofError(f"git grep failed rc={rc}")
        return f"/{check['pattern']}/ absent from {', '.join(check['paths'])}"
    if kind == "path_exists":
        for rel in check["paths"]:
            _read_blob(repo, sha, rel)
        return f"{len(check['paths'])} path(s) present at {sha[:12]}"
    if kind == "json_equals":
        got = _pointer(json.loads(_read_blob(repo, sha, check["path"])), check["pointer"])
        if got != check["equals"]:
            raise ProofError(f"{check['path']}#{check['pointer']}={got!r} != {check['equals']!r}")
        return f"{check['path']}#{check['pointer']} == {check['equals']!r}"
    if kind == "ancestor":
        commit = str(check["commit"])
        if not SHA40.fullmatch(commit):
            raise ProofError("ancestor commit must be 40-hex")
        rc, _ = _git(repo, "merge-base", "--is-ancestor", commit, sha)
        if rc != 0:
            raise ProofError(f"{commit[:12]} is not an ancestor of {sha[:12]} (rc={rc})")
        return f"{commit[:12]} is an ancestor of deployed {sha[:12]}"
    if kind == "merged_prs_ancestors":
        prs = (ctx.static.get("merged") or {}).get("pull_requests") or []
        if not prs:
            raise ProofError("static-evidence merged.pull_requests missing")
        for pr in prs:
            name = {"ajoe734/pantheon": "be", "ajoe734/execute-plans": "fe"}.get(pr.get("repo"))
            if name is None or not SHA40.fullmatch(str(pr.get("merge_commit"))):
                raise ProofError(f"malformed merged PR record {pr.get('number')!r}")
            prepo, psha = _repo_for(ctx, name)
            rc, _ = _git(prepo, "merge-base", "--is-ancestor", pr["merge_commit"], psha)
            if rc != 0:
                raise ProofError(f"{pr['repo']}#{pr.get('number')} {pr['merge_commit'][:12]} not an ancestor of deployed {psha[:12]}")
        return f"{len(prs)} merged PR commits are ancestors of their deployed revisions"
    if kind == "pytest":
        nodes = [_safe_rel(n.split("::")[0]) and n for n in check["nodes"]]
        proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *nodes],
                              cwd=str(repo), capture_output=True, text=True, timeout=int(check.get("timeout", 600)),
                              check=False)
        tail = (proc.stdout.strip().splitlines() or ["no output"])[-1]
        if proc.returncode != 0:
            raise ProofError(f"pytest rc={proc.returncode}: {tail}")
        if re.search(r"\bskipped\b|no tests ran", tail):
            raise ProofError(f"pytest did not execute every selected test: {tail}")  # a skip is not a pass
        return f"pytest {len(nodes)} node(s): {tail}"
    if kind == "fe_vitest":
        files = [_safe_rel(f) for f in check["files"]]
        if not (Path(repo) / "node_modules" / ".bin" / "vitest").is_file():
            raise ProofError("FE dependencies are not installed (npm ci) in the execute-plans checkout")
        proc = subprocess.run(["npx", "--no-install", "vitest", "run", "--maxWorkers=2", *files], cwd=str(repo),
                              capture_output=True, text=True, timeout=int(check.get("timeout", 900)), check=False,
                              env={**os.environ, "CI": "1", "NO_COLOR": "1", "FORCE_COLOR": "0"})
        out = proc.stdout + proc.stderr
        summary = " | ".join(line.strip() for line in out.splitlines() if re.match(r"\s*(Test Files|Tests)\s", line))
        if proc.returncode != 0:
            detail = summary
            if not detail:  # e.g. globalSetup threw: the headline sits far above the stack tail
                headlines = dict.fromkeys(l.strip()[:200] for l in out.splitlines() if re.search(r"Error:|\bFAIL\b", l))
                detail = " | ".join([*list(headlines)[:5], out.strip()[-320:]])
            raise ProofError(f"vitest rc={proc.returncode}: {detail}")
        if not re.search(r"Tests\s+\d+ passed", out) or re.search(r"\b(skipped|todo|failed)\b", summary):
            raise ProofError(f"vitest did not pass every test: {summary}")
        return f"vitest {len(files)} file(s): {summary}"
    if kind == "fe_plugin_manifest_parity":
        dist = _fe_production_build(Path(repo), int(check.get("timeout", 900)))
        proc = subprocess.run(["node", "scripts/generate-plugin-manifest.mjs", "--check", str(dist)], cwd=str(repo),
                              capture_output=True, text=True, timeout=120, check=False)
        out = (proc.stdout + proc.stderr).strip()
        if proc.returncode != 0:
            raise ProofError(f"plugin manifest parity rc={proc.returncode}: {out[-200:]}")
        return f"production build matches the plugin catalog, loader map and manifest: {out.splitlines()[-1] if out else 'ok'}"
    if kind == "fe_build_budget":
        return _fe_build_budget(Path(repo), check)
    raise ProofError(f"unknown source check type {kind!r}")


def run_source_checks(ctx: Context, ledger: Ledger) -> None:
    for check in ctx.fixtures.get("source_checks") or []:
        keys = [k for k in check.get("keys", []) if k in all_keys()]
        label = str(check.get("id") or check.get("type"))
        if not keys:
            ledger.notes.append(f"source check {label} declares no valid evidence keys; ignored")
            continue
        try:
            ledger.record(keys, True, f"source:{label}: {run_source_check(ctx, check)}")
        except (ProofError, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            ledger.record(keys, False, f"source:{label} FAILED: {exc}")


def run_pg_checks(ctx: Context, ledger: Ledger) -> None:
    """Scalar PG16 assertions through remote_psql (read-only SELECT/EXPLAIN only)."""
    for check in ctx.fixtures.get("pg_checks") or []:
        keys = [k for k in check.get("keys", []) if k in all_keys()]
        label = str(check.get("id"))
        if not keys:
            continue
        try:
            sql = str(check["sql"])
            if not re.match(r"^\s*(select|with|show)\b", sql, re.I) or re.search(r"\b(insert|update|delete|drop|alter|truncate|create|grant)\b", sql, re.I):
                raise ProofError("pg check must be a read-only SELECT")
            got = remote_psql(ctx, sql).splitlines()[-1].strip()
            if "equals" in check and got != str(check["equals"]):
                raise ProofError(f"{got!r} != {check['equals']!r}")
            if "gte" in check and not float(got) >= float(check["gte"]):
                raise ProofError(f"{got} < {check['gte']}")
            if "lte" in check and not float(got) <= float(check["lte"]):
                raise ProofError(f"{got} > {check['lte']}")
            ledger.record(keys, True, f"pg:{label}={got}")
        except (ProofError, KeyError, ValueError, IndexError) as exc:
            ledger.record(keys, False, f"pg:{label} FAILED: {exc}")


def playwright_page_probe(url: str, steps: Mapping[str, Any]) -> list[str]:
    """Open ``url`` in Chromium; return a list of failures (empty = every assertion held).

    Any playwright error (navigation failure, timeout, ...) becomes a ProofError so the runner fails closed."""
    try:
        from playwright.sync_api import Error as PlaywrightError  # type: ignore[import-not-found]
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ProofError("playwright is not installed") from exc
    failures: list[str] = []
    errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                page.on("pageerror", lambda e: errors.append(str(e)[:200]))
                page.goto(url, wait_until="networkidle", timeout=45_000)
                for selector in steps.get("selectors_present", []):
                    if page.locator(selector).count() < 1:
                        failures.append(f"selector {selector} absent")
                for text in steps.get("text_absent", []):
                    if text in page.content():
                        failures.append(f"text {text!r} present")
                for rx in steps.get("text_absent_regex", []):
                    hit = re.search(rx, page.inner_text("body") + page.content(), re.I)
                    if hit:
                        failures.append(f"internal token {hit.group(0)!r} present")
                expr = steps.get("evaluate_true")
                if expr and page.evaluate(expr) is not True:
                    failures.append(f"evaluate {expr!r} not true")
            finally:
                browser.close()
    except PlaywrightError as exc:
        raise ProofError(f"playwright probe of {url} failed: {str(exc).splitlines()[0][:200]}") from exc
    return failures + ([f"pageerror: {e}" for e in errors] if steps.get("fail_on_pageerror") else [])


def run_browser_checks(ctx: Context, ledger: Ledger,
                       probe: Callable[[str, Mapping[str, Any]], "list[str]"] | None = None) -> None:
    for check in ctx.fixtures.get("browser_checks") or []:
        keys = [k for k in check.get("keys", []) if k in all_keys()]
        if not keys:
            continue
        label = str(check.get("id"))
        try:
            if ctx.browser is None:
                raise ProofError("no headless browser available; fail closed")
            failures = (probe or playwright_page_probe)(ctx.fe + str(check.get("path", "/")), check)
            ledger.record(keys, not failures, f"browser:{label}: " + ("ok" if not failures else "; ".join(failures[:3])))
        except (ProofError, OSError, RuntimeError) as exc:
            ledger.record(keys, False, f"browser:{label} FAILED: {exc}")


def run_writer_budget(ctx: Context, ledger: Ledger) -> dict[str, Any]:
    measured: dict[str, float] = {}
    for key, sql in (ctx.fixtures.get("writer_budget_sql") or {}).items():
        if key not in verifier.WRITER_CEILINGS or ctx.shell is None:
            continue
        try:
            measured[key] = float(remote_psql(ctx, str(sql)).splitlines()[-1])
        except (ProofError, ValueError, IndexError):
            ledger.notes.append(f"writer_budget.{key} not measurable")
    users = ctx.fixtures.get("hosted_active_users")
    users_sql = ctx.fixtures.get("hosted_active_users_sql")
    if users is None and users_sql and ctx.shell is not None:  # measured count, never a hard-coded guess
        try:
            users = int(remote_psql(ctx, str(users_sql)).splitlines()[-1])
        except (ProofError, ValueError, IndexError):
            ledger.notes.append("writer_budget.hosted_active_users not measurable")
    return {"hosted_active_users": users if isinstance(users, int) and not isinstance(users, bool) else None,
            "measured": measured}


def check_edge(ctx: Context, ledger: Ledger, fetch: Callable[[str], Mapping[str, Any]],
               raw: verifier.RawFetch, manifest_path: Path | None = None) -> dict[str, Any]:
    """Reuse the verifier's live read-only assertions, then add a real-browser CSP check (fail closed)."""
    live = verifier.live_checks(ctx.fe, ctx.bff, fetch, raw, manifest_path or verifier.STORAGE_MANIFEST,
                                expected=expected_pair(ctx))
    for name, result in live.items():
        ledger.record(("delivery_truth.checks.complete",), result["status"] == "passed",
                      f"live:{name} {'; '.join(result['problems'])}".strip())
    csp = live.get("csp_baseline", {})
    ledger.record(("vega_lite.checks.csp_allowlist",), csp.get("status") == "passed", "live Caddy CSP baseline")
    ledger.record(("vega_lite.checks.csp_allowlist",), live.get("lazy_bundle", {}).get("status") == "passed",
                  "FE lazy bundle served")
    if ctx.browser is None:
        ledger.record(("vega_lite.checks.csp_allowlist",), False, "no headless browser available; fail closed")
    else:
        try:
            violations = ctx.browser(ctx.fe)
            ledger.record(("vega_lite.checks.csp_allowlist",), not violations,
                          "browser: " + ("no CSP violations" if not violations else "; ".join(violations[:3])))
        except (ProofError, OSError, RuntimeError) as exc:
            ledger.record(("vega_lite.checks.csp_allowlist",), False, f"browser check FAILED: {exc}")
    return live


def playwright_browser_check(fe_url: str) -> list[str]:
    try:
        from playwright.sync_api import Error as PlaywrightError  # type: ignore[import-not-found]
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ProofError("playwright is not installed") from exc
    violations: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                page.on("console", lambda m: violations.append(m.text[:200])
                        if "content security policy" in m.text.lower() else None)
                page.goto(fe_url, wait_until="networkidle", timeout=45_000)
            finally:
                browser.close()
    except PlaywrightError as exc:
        raise ProofError(f"playwright check of {fe_url} failed: {str(exc).splitlines()[0][:200]}") from exc
    return violations


# --------------------------------------------------------------------------- evidence assembly

def build_evidence(ledger: Ledger, observed: Mapping[str, Any], *, static: Mapping[str, Any],
                   writer_budget: Mapping[str, Any], manifest_path: Path, head_sha: str,
                   expected: Mapping[str, Any]) -> dict[str, Any]:
    """``exact_pair`` is the EXPECTED identity (CLI SHAs + reviewed static evidence); served facts stay in
    ``observed`` and are compared by the verifier, never copied into the expectation."""
    now = verifier._now().isoformat().replace("+00:00", "Z")
    pair = {"backend_sha": expected.get("backend_sha"), "frontend_sha": expected.get("frontend_sha"),
            "registry_release": expected.get("registry_release"), "plugin_artifacts": expected.get("plugin_artifacts") or []}
    areas: dict[str, Any] = {}
    unproven: list[str] = []
    for area, blocks in REQUIRED.items():
        entry: dict[str, Any] = {"observed_at": now, "exact_pair": dict(pair), "evidence_refs": []}
        area_ok = True
        for fld, keys in blocks:
            block: dict[str, Any] = {}
            for key in keys:
                full = f"{area}.{fld}.{key}"
                if ledger.proven(full):
                    block[key] = {"passed": True, "observed_by": ledger.refs(full)}
                else:
                    block[key] = False
                    area_ok = False
                    if full not in ledger.outcomes:
                        unproven.append(full)
                entry["evidence_refs"].extend(ledger.refs(full))
            entry[fld] = block
        attest = (static.get("area_attestations") or {}).get(area) if isinstance(static, Mapping) else None
        if area == "workspace_lifecycle":
            entry["strategy_lenses"] = (static.get("strategy_lenses") if isinstance(static, Mapping) else None) or []
        if isinstance(attest, Mapping) and attest.get("evidence_refs") and area_ok is False:
            entry["attested_not_observed"] = True  # recorded for reviewers; never flips a false key to true
        entry["evidence_refs"] = sorted(set(entry["evidence_refs"])) or [f"{TASK_ID}:no-observation"]
        entry["result"] = "passed" if area_ok else "failed"
        areas[area] = entry
    rep = verifier.Report()
    verifier.check_storage_manifest(rep, {"storage_manifest": {
        "registered": True, "manifest_sha256": "0" * 64, "commit": "0" * 40}}, manifest_path)
    registered = not rep.problems
    manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest() if manifest_path.is_file() else ""
    evidence: dict[str, Any] = {
        "schema_version": verifier.EVIDENCE_SCHEMA, "generated_by": TASK_ID, "generated_at": now,
        "exact_pair": pair, "observed_identity": {k: observed.get(k) for k in (
            "frontend_sha", "backend_sha", "bff_version_sha", "registry_release", "plugin_artifacts",
            *verifier.OBSERVED_PROVENANCE, "deployment_state", "identity_conflicts", "drift")},
        "areas": areas, "unproven_keys": sorted(unproven),
        "storage_manifest": {"registered": registered, "manifest_sha256": manifest_sha, "commit": head_sha},
        "writer_budget": {k: v for k, v in writer_budget.items() if v is not None},
        "notes": ledger.notes,
    }
    for static_key in ("merged", "retirement_ledger"):
        if isinstance(static, Mapping) and static_key in static:
            evidence[static_key] = static[static_key]
    return evidence


def make_ssh_shell() -> ShellRunner | None:
    if not SSH_SCRIPT.is_file() or not os.environ.get("DEV_DEPLOY_SSH_HOST"):
        return None

    def run(command: str) -> tuple[int, str]:
        proc = subprocess.run([str(SSH_SCRIPT), "exec", command], capture_output=True, text=True, timeout=120,
                              check=False, env=os.environ.copy())
        return proc.returncode, proc.stdout
    return run


def execute(ctx: Context, *, fetch: Callable[[str], Mapping[str, Any]], raw: verifier.RawFetch,
            static: Mapping[str, Any], creds: Mapping[str, tuple[str, str]], manifest_path: Path,
            head_sha: str, ancestry: verifier.Ancestry) -> tuple[dict[str, Any], dict[str, Any]]:
    ledger = Ledger()
    edge: Mapping[str, Any] = {}
    ctx.static = static or ctx.static
    try:
        # Share the first manifest read with the fixture check only. Repeat reads must detect drift.
        first_read = lru_cache(maxsize=3)(fetch)
        observed, problems = check_identity(ctx, first_read)
    except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
        observed, problems = {}, [f"cannot observe deployment: {exc}"]
    ledger.record(("delivery_truth.checks.complete",), not problems,
                  "identity parity: " + ("exact FE/BFF/Registry/plugin identities match" if not problems else "; ".join(problems)))
    fixture_failure = None
    if not problems and ("plugin_widget_payload" in ctx.fixtures or "vega_widget_payload" in ctx.fixtures):
        try:
            check_plugin_fixture(ctx, observed, first_read(f"{ctx.fe}/plugin-manifest.json"))
        except (ProofError, ImportError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            fixture_failure = f"fixtures.plugin_widget_payload FAILED: {exc}"
            ledger.record(("library_experience.journeys.journey_5", "plugin_runtime.cases.pinned_artifacts"),
                          False, fixture_failure)
            problems.append(fixture_failure)
    if not problems:
        try:
            for name, (cid, secret) in creds.items():
                setattr(ctx, name, login(ctx, name, cid, secret))
            if len({getattr(ctx, n).subject for n in creds}) != len(creds):  # type: ignore[attr-defined]
                raise ProofError("operator/peer/viewer dev-login identities must be distinct")
            resolve_auto_fixtures(ctx)
            ledger.notes.extend(ctx.discovery_errors)
            edge = check_edge(ctx, ledger, fetch, raw, manifest_path)
            check_library(ctx, ledger)
            check_concurrent_tenants(ctx, ledger)
            check_plugin_status_lease(ctx, ledger)
            check_postgres(ctx, ledger)
            run_fixture_probes(ctx, ledger)
            run_source_checks(ctx, ledger)
            run_pg_checks(ctx, ledger)
            run_browser_checks(ctx, ledger)
        except (ProofError, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            ledger.notes.append(f"run aborted: {exc}")
        finally:
            cleanup(ctx, ledger)
    budget = run_writer_budget(ctx, ledger) if not problems else {}
    live = verifier.live_checks(ctx.fe, ctx.bff, fetch, raw, manifest_path,
                                expected=expected_pair(ctx)) if observed else {}
    record = dict(observed)
    for checks in (edge, live):  # every repeat read is held to the same identities; drift is kept as evidence
        parity = checks.get("identity_parity") or {}
        seen = parity.get("observed")
        if not seen:
            continue
        drift = list(parity["problems"]) + [
            f"{key} changed between reads: {observed.get(key)!r} -> {seen.get(key)!r}"
            for key in verifier.OBSERVED_PROVENANCE if seen.get(key) != observed.get(key)]
        if drift:
            record["identity_conflicts"] = [*record.get("identity_conflicts", []), *drift]
            record["drift"] = [*record.get("drift", []), seen]
            ledger.record(("delivery_truth.checks.complete",), False, "repeat observation: " + "; ".join(drift))
    evidence = build_evidence(ledger, record, static=static, writer_budget=budget,
                              manifest_path=manifest_path, head_sha=head_sha, expected=expected_pair(ctx))
    report = verifier.verify(evidence, observed, manifest_path=manifest_path, live=live, ancestry=ancestry) \
        if observed else {"overall_status": "failed", "problems": problems}
    if fixture_failure:
        report["problems"].insert(0, fixture_failure)
    return evidence, report


def _load_json(path: str | None) -> Mapping[str, Any]:
    if not path:
        return {}
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: Sequence[str] | None = None, *, transport: Transport | None = None,
         fetch: Callable[[str], Mapping[str, Any]] | None = None, raw: verifier.RawFetch | None = None,
         shell: ShellRunner | None = None, browser: BrowserCheck | None = None,
         ancestry: verifier.Ancestry | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--bff-base-url", required=True)
    p.add_argument("--fe-base-url", required=True)
    p.add_argument("--expected-bff-sha", required=True)
    p.add_argument("--expected-fe-sha", required=True)
    p.add_argument("--tenant-id", default="tenant-dev")
    p.add_argument("--foreign-tenant-id", default="tenant-dev-forbidden-proof")
    p.add_argument("--fixtures", help="JSON fixtures (assets, workspaces, probes, SQL)")
    p.add_argument("--static-evidence", help="reviewed JSON with merged / retirement_ledger / strategy_lenses")
    p.add_argument("--fe-repo", type=Path, default=Path(os.environ["ACCEPTANCE_FE_REPO"])
                   if os.environ.get("ACCEPTANCE_FE_REPO") else None)
    p.add_argument("--be-repo", type=Path, default=REPO_ROOT,
                   help="checkout of the deployed backend revision (default: the runner's own checkout)")
    p.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = p.parse_args(argv)
    for url in (args.bff_base_url, args.fe_base_url):
        if not url.startswith("https://"):
            print(f"refusing non-https origin: {url}", file=sys.stderr)
            return 2
    for label, sha in (("BFF", args.expected_bff_sha), ("FE", args.expected_fe_sha)):
        if not SHA40.fullmatch(sha):
            print(f"expected {label} SHA must be 40-hex", file=sys.stderr)
            return 2
    env = os.environ
    creds = {"operator": (env.get("AGORA_HOSTED_OPERATOR_CLIENT_ID", "pantheon-dev-operator-a-v1"),
                          env.get("AGORA_HOSTED_OPERATOR_CLIENT_SECRET", "")),
             "peer": (env.get("AGORA_HOSTED_PEER_CLIENT_ID", "pantheon-dev-operator-b-v1"),
                      env.get("AGORA_HOSTED_PEER_CLIENT_SECRET", "")),
             "viewer": (env.get("AGORA_HOSTED_VIEWER_CLIENT_ID", "pantheon-dev-viewer-v1"),
                        env.get("AGORA_HOSTED_VIEWER_CLIENT_SECRET", ""))}
    if env.get("AGORA_HOSTED_ADMIN_CLIENT_SECRET"):
        creds["admin"] = (env.get("AGORA_HOSTED_ADMIN_CLIENT_ID", "pantheon-dev-admin-test"),
                          env["AGORA_HOSTED_ADMIN_CLIENT_SECRET"])
    if not all(secret for _, secret in creds.values()):
        print("operator, peer and viewer client secrets are all required", file=sys.stderr)
        return 2
    secrets = [s for _, s in creds.values()]
    client = Client(args.bff_base_url, transport or default_transport)
    ctx = Context(bff=args.bff_base_url.rstrip("/"), fe=args.fe_base_url.rstrip("/"),
                  expected_bff_sha=args.expected_bff_sha, expected_fe_sha=args.expected_fe_sha,
                  tenant_id=args.tenant_id, foreign_tenant_id=args.foreign_tenant_id, client=client,
                  fixtures=_load_json(args.fixtures), shell=shell if shell is not None else make_ssh_shell(),
                  browser=browser if browser is not None else playwright_browser_check,
                  be_repo=args.be_repo, fe_repo=args.fe_repo, static=_load_json(args.static_evidence))
    head = subprocess.run(["git", "-C", str(args.be_repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=False).stdout.strip()
    evidence, report = execute(
        ctx, fetch=fetch or verifier._fetch_json, raw=raw or verifier._fetch_raw, static=_load_json(args.static_evidence),
        creds=creds, manifest_path=args.be_repo / "docs" / "operations" / "storage-manifest.json",
        head_sha=head if SHA40.fullmatch(head) else "0" * 40,
        ancestry=ancestry or verifier.make_git_ancestry(args.be_repo, args.fe_repo))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(redact(evidence, secrets), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(redact({"overall_status": report.get("overall_status"),
                              "delivery_states": report.get("delivery_states"),
                              "problems": report.get("problems", [])[:40],
                              "unproven_keys": evidence["unproven_keys"]}, secrets), indent=2))
    return 0 if verifier.is_accepted(report) else 1


if __name__ == "__main__":
    sys.exit(main())
